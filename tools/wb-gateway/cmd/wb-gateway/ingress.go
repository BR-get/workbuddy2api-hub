package main

import (
	"context"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"strings"
	"sync"
	"time"
)

type gateway struct {
	upstream          *http.Transport
	mode              string
	pending           int
	attempts, unacked uint64
	active            sync.WaitGroup
	cfg               bootstrap
	transport         *http.Transport
	proxy             *httputil.ReverseProxy
	stop              chan struct{}
	mu                sync.Mutex
	draining          bool
	grace             time.Duration
	inflight          int
	hits              map[string]map[string]uint64
}

func (g *gateway) beginDrain(ms int) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.draining {
		return
	}
	g.draining = true
	if ms > 0 && ms < int(g.grace/time.Millisecond) {
		g.grace = time.Duration(ms) * time.Millisecond
	}
	close(g.stop)
}

// Renew deadlines on progress so healthy SSE streams have no total time limit.
type ipcConn struct{ net.Conn }

func (c ipcConn) Read(p []byte) (int, error) {
	c.SetReadDeadline(time.Now().Add(5 * time.Minute))
	return c.Conn.Read(p)
}
func (c ipcConn) Write(p []byte) (int, error) {
	c.SetWriteDeadline(time.Now().Add(30 * time.Second))
	return c.Conn.Write(p)
}

type streamWriter struct{ http.ResponseWriter }

func (w streamWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
func (w streamWriter) deadline() {
	http.NewResponseController(w.ResponseWriter).SetWriteDeadline(time.Now().Add(30 * time.Second))
}
func (w streamWriter) WriteHeader(code int)        { w.deadline(); w.ResponseWriter.WriteHeader(code) }
func (w streamWriter) Write(p []byte) (int, error) { w.deadline(); return w.ResponseWriter.Write(p) }
func (w streamWriter) FlushError() error {
	w.deadline()
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func strip(h http.Header) {
	for k := range h {
		name := strings.ToLower(strings.ReplaceAll(k, "_", "-"))
		if strings.HasPrefix(name, "x-wb-internal") || strings.HasPrefix(name, "x-forwarded") || strings.HasPrefix(name, "forwarded") ||
			name == "x-wb-client-ip" || name == "x-real-ip" || name == "true-client-ip" || name == "cf-connecting-ip" || name == "x-client-ip" {
			delete(h, k)
		}
	}
}

func newGateway(b bootstrap) *gateway {
	g := &gateway{cfg: b, stop: make(chan struct{}), grace: time.Duration(b.DrainMS) * time.Millisecond, hits: make(map[string]map[string]uint64)}
	g.mode = "passthrough"
	g.upstream = newUpstreamTransport()
	if g.grace == 0 {
		g.grace = 30 * time.Second
	}
	for _, kind := range []string{"delegate", "native", "rejected"} {
		g.hits[kind] = map[string]uint64{"chat": 0, "responses": 0, "messages": 0, "other": 0}
	}
	if b.enabled("chat") || b.enabled("responses") || b.enabled("messages") {
		g.mode = "native"
	}
	target, _ := url.Parse(b.Internal)
	dialer := net.Dialer{Timeout: 3 * time.Second}
	g.transport = &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			conn, err := dialer.DialContext(ctx, "tcp4", target.Host)
			if err != nil {
				return nil, err
			}
			return ipcConn{conn}, nil
		},
		DisableCompression: true, MaxIdleConnsPerHost: 64, IdleConnTimeout: 60 * time.Second,
		ResponseHeaderTimeout: 5 * time.Minute, ExpectContinueTimeout: time.Second,
	}
	g.proxy = &httputil.ReverseProxy{
		Transport: g.transport, FlushInterval: -1, ErrorLog: log.New(io.Discard, "", 0),
		Rewrite: func(p *httputil.ProxyRequest) {
			out := p.Out
			out.URL.Scheme, out.URL.Host, out.Host = "http", target.Host, p.In.Host
			out.URL.RawQuery = p.In.URL.RawQuery
			out.Trailer = nil
			strip(out.Header)
			peer, _, _ := net.SplitHostPort(p.In.RemoteAddr)
			out.Header.Set(tokenHeader, b.Token)
			out.Header.Set(ipHeader, peer)
		},
		ModifyResponse: func(res *http.Response) error {
			strip(res.Header)
			res.Trailer = nil
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			http.Error(w, "gateway unavailable", http.StatusBadGateway)
		},
	}
	return g
}

func route(p string) string {
	switch strings.TrimRight(strings.TrimPrefix(p, "/v1"), "/") {
	case "/chat/completions", "/completions":
		return "chat"
	case "/responses", "/responses/compact":
		return "responses"
	case "/messages", "/messages/count_tokens":
		return "messages"
	}
	return "other"
}

func reserved(p string) bool {
	p = strings.ToLower(strings.ReplaceAll(p, "\\", "/"))
	for _, candidate := range []string{"/" + strings.TrimLeft(p, "/"), path.Clean("/" + p)} {
		if candidate == "/_internal" || strings.HasPrefix(candidate, "/_internal/") {
			return true
		}
	}
	return false
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	key := route(r.URL.Path)
	code := 0
	switch {
	case reserved(r.URL.Path):
		code = 404
	case r.Method == "CONNECT" || r.Header.Get("Upgrade") != "":
		code = 400
	}

	g.mu.Lock()
	if g.draining {
		code = 503
	}
	if code != 0 {
		g.hits["rejected"][key]++
		g.mu.Unlock()
		if code == http.StatusNotFound {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.WriteHeader(code)
			_, _ = w.Write([]byte(`{"error": {"message": "not found", "type": "invalid_request_error", "code": 404}}`))
			return
		}
		http.Error(w, http.StatusText(code), code)
		return
	}
	g.active.Add(1)
	g.inflight++
	g.mu.Unlock()
	defer g.active.Done()
	defer func() { g.mu.Lock(); g.inflight--; g.mu.Unlock() }()
	if g.cfg.enabled(key) && g.tryNative(streamWriter{w}, r, key) {
		return
	}
	g.hit("delegate", key)
	g.proxy.ServeHTTP(streamWriter{w}, r)
}

func (g *gateway) hit(bucket, key string) {
	g.mu.Lock()
	g.hits[bucket][key]++
	g.mu.Unlock()
}

func (b bootstrap) enabled(key string) bool {
	for _, k := range b.NativeRoutes {
		if k == key {
			return true
		}
	}
	return false
}
