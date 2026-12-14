package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDiskSettingsUpstreamTimeouts(t *testing.T) {
	diskSettingsEnv(t)

	// Missing upstream block uses wb_settings.py defaults: 120s header, 300s idle/body.
	var p deepPolicy
	if err := diskSettings([]byte(`{"api_keys":[]}`), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 120000 || p.Upstream.idleMS("deepseek-v4.1-flash", "max") != 300000 || p.Upstream.bodyMS("deepseek-v4.1-flash", "max") != 300000 {
		t.Fatalf("unexpected defaults: header=%d idle=%d body=%d",
			p.Upstream.headerMS(), p.Upstream.idleMS("deepseek-v4.1-flash", "max"), p.Upstream.bodyMS("deepseek-v4.1-flash", "max"))
	}

	// Custom idle timeout is preserved when body_timeout_seconds stays at default 300 with no overrides.
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":{"header_timeout_seconds":150,"idle_timeout_seconds":600,"body_timeout_seconds":300}}`), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 150000 || p.Upstream.idleMS("demo", "") != 600000 || p.Upstream.bodyMS("demo", "") != 300000 {
		t.Fatalf("unexpected custom idle: header=%d idle=%d body=%d",
			p.Upstream.headerMS(), p.Upstream.idleMS("demo", ""), p.Upstream.bodyMS("demo", ""))
	}

	// Explicit body overrides follow model|effort > model > effort > base, case-insensitive, stripping -sg/-cn.
	const raw = `{"api_keys":[],"upstream":{
		"header_timeout_seconds":15.0,
		"idle_timeout_seconds":600,
		"body_timeout_seconds":240,
		"body_timeout_by_effort":{"high":420},
		"body_timeout_by_model":{"hy4flash-free":180},
		"body_timeout_by_model_effort":{"hy4flash-free|max":600}
	}}`
	if err := diskSettings([]byte(raw), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 15000 {
		t.Fatalf("headerMS=%d want 15000", p.Upstream.headerMS())
	}
	if got := p.Upstream.bodyMS("HY4FLASH-FREE-SG", "MAX"); got != 600000 {
		t.Fatalf("model|effort bodyMS=%d want 600000", got)
	}
	if got := p.Upstream.bodyMS("hy4flash-free-cn", "low"); got != 180000 {
		t.Fatalf("model bodyMS=%d want 180000", got)
	}
	if got := p.Upstream.bodyMS("other", "high"); got != 420000 {
		t.Fatalf("effort bodyMS=%d want 420000", got)
	}
	if got := p.Upstream.bodyMS("other", "low"); got != 240000 {
		t.Fatalf("base bodyMS=%d want 240000", got)
	}
	// With body overrides / non-300 body timeout, stream idle follows body timeout.
	if got := p.Upstream.idleMS("hy4flash-free", "max"); got != 600000 {
		t.Fatalf("idleMS with overrides=%d want 600000", got)
	}
	if got := p.Upstream.idleMS("other", "low"); got != 240000 {
		t.Fatalf("idleMS with explicit non-default body=%d want 240000", got)
	}

	// Non-object upstream fails closed without clobbering existing policy.
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":"bad"}`), &p); err == nil {
		t.Fatal("expected error for non-object upstream")
	}
	if p.Upstream.headerMS() != 15000 {
		t.Fatal("policy mutated on invalid upstream")
	}
}

func TestDeepEngineAppliesPolicyHeaderTimeout(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		select {
		case <-time.After(80 * time.Millisecond):
		case <-r.Context().Done():
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	run := func(headerSec float64) (int, bool, int) {
		g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
		defer g.transport.CloseIdleConnections()
		defer g.upstream.CloseIdleConnections()
		g.deep = mediaEngine(t, mediaDB(t), "test")
		g.deep.standalone = true
		file := filepath.Join(t.TempDir(), "settings.json")
		p := &deepPolicy{
			Settings: file,
			Default:  "cn",
			Upstream: deepUpstreamTimeouts{HeaderSeconds: headerSec, IdleSeconds: 5, BodySeconds: 5},
		}
		p.Digest = saveAuthority(t, file, map[string]float64{"header_timeout_seconds": headerSec})
		p.Limit, p.WaitMS = 4, 2000
		p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
		p.Accounts = []dispatch.Account{{Enabled: true, UID: "account", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock"}}}
		if !g.deep.install(p) {
			t.Fatal("install failed")
		}
		req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer synthetic")
		rec := httptest.NewRecorder()
		g.deepRequest(rec, req, "chat")
		_, unresolved, err := g.deep.store.Counts()
		if err != nil {
			t.Fatal(err)
		}
		return rec.Code, g.deep.blocked.Load(), unresolved
	}

	// Larger configured header timeout succeeds without blocking the ledger.
	if code, blocked, unresolved := run(2.0); code != 200 || blocked || unresolved != 0 {
		t.Fatalf("expected 200/unblocked with 2s header timeout; got code=%d blocked=%t unresolved=%d", code, blocked, unresolved)
	}

	// Tighter configured header timeout actually takes effect (proving deep_engine wires HeaderMS).
	if code, blocked, unresolved := run(0.02); code != 503 || !blocked || unresolved != 1 {
		t.Fatalf("expected 503/blocked with 20ms header timeout; got code=%d blocked=%t unresolved=%d", code, blocked, unresolved)
	}
}
