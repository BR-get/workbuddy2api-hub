package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"

	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

var errDiskPolicy = errors.New("local policy unavailable; check settings, account files and restore state")

func restoreClear(dir string) bool {
	control := filepath.Join(dir, ".wb-data-backup")
	if _, err := os.Lstat(control); os.IsNotExist(err) {
		return true
	}
	if !localDirectory(control) {
		return false
	}
	file := filepath.Join(control, "state.json")
	if _, err := os.Lstat(file); os.IsNotExist(err) {
		return true
	}
	raw, ok := localRead(file)
	var state struct{ Phase string }
	if !ok || !unambiguousJSON(raw) || json.Unmarshal(raw, &state) != nil {
		return false
	}
	switch state.Phase {
	case "ready", "restored", "failed", "cancelled":
		return true
	}
	return false
}

// Require a coherent directory revision across reading, binding and publishing.
// New accounts, deletions and same-size atomic replacements all change the hash.
func diskRevision(dir string) ([32]byte, error) {
	var rev [32]byte
	if !localDirectory(dir) || !restoreClear(dir) {
		return rev, errDiskPolicy
	}
	files, err := os.ReadDir(dir)
	if err != nil {
		return rev, errDiskPolicy
	}
	h := sha256.New()
	for _, f := range files {
		if !strings.HasSuffix(f.Name(), ".json") {
			continue
		}
		b, ok := localRead(filepath.Join(dir, f.Name()))
		if !ok {
			return rev, errDiskPolicy
		}
		name, data := sha256.Sum256([]byte(f.Name())), sha256.Sum256(b)
		h.Write(name[:])
		h.Write(data[:])
	}
	copy(rev[:], h.Sum(nil))
	return rev, nil
}

func readDiskPolicy(dir string) (*deepPolicy, error) {
	p := &deepPolicy{AccountsDir: dir, Settings: filepath.Join(dir, "settings.json")}
	data, ok := localRead(p.Settings)
	sum := sha256.Sum256(data)
	p.Digest = hex.EncodeToString(sum[:])
	raw := bytes.TrimPrefix(data, []byte{0xef, 0xbb, 0xbf})
	if !ok || !utf8.Valid(raw) || !unambiguousJSON(raw) {
		return nil, errDiskPolicy
	}
	if err := diskSettings(raw, p); err != nil {
		return nil, err
	}
	if p.localLimits(raw) != nil || diskAccounts(dir, raw, p) != nil {
		return nil, errDiskPolicy
	}
	// This policy has no supervisor lease. Quotas roll over at local midnight.
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WB_MAX_CONCURRENT_CHAT"))) {
	case "auto", "pool", "dynamic":
		p.Limit = max(32, len(p.Accounts))
	}
	p.ValidUntil = 0
	p.Since = 0
	p.local = newAutonomy(dir)
	p.local.capture(p)
	if !p.current() {
		return nil, errDiskPolicy
	}
	return p, nil
}

type diskWatcher struct {
	dir      string
	engine   *deepEngine
	revision [32]byte
	next     time.Time
}

func (w *diskWatcher) reload(now time.Time) bool {
	before, err := diskRevision(w.dir)
	if err == nil {
		if before == w.revision && now.Before(w.next) && w.engine.policy.Load().current() {
			return true
		}
		p, e := readDiskPolicy(w.dir)
		if e == nil {
			after, e := diskRevision(w.dir)
			if e == nil && before == after && w.engine.install(p) {
				w.revision = before
				// Recompute time-based holds even when no files changed.
				w.next = now.Add(30 * time.Second)
				return true
			}
		}
	}
	// Never retain a permissive snapshot on a parse error or torn update.
	w.engine.policy.Store(nil)
	return false
}

func (w *diskWatcher) watch(ctx context.Context) {
	tick := time.NewTicker(time.Second)
	defer tick.Stop()
	var refreshing chan error
	valid := true
	defer func() {
		if refreshing != nil {
			<-refreshing
		}
	}()
	for {
		select {
		case <-ctx.Done():
			return
		case err := <-refreshing:
			refreshing = nil
			if err != nil {
				log.Print("local credential renewal failed; retry deferred")
			}
		case <-tick.C:
		}
		now := time.Now()
		ok := w.reload(now)
		if valid != ok {
			log.Printf("local policy available=%t", ok)
			valid = ok
		}
		if !ok || refreshing != nil {
			continue
		}
		if uid := w.engine.renewDue(w.engine.policy.Load(), now.Unix()); uid != "" {
			refreshing = make(chan error, 1)
			go func(done chan error) {
				c, cancel := context.WithTimeout(ctx, 25*time.Second)
				defer cancel()
				done <- diskRefresh(c, w.dir, uid)
			}(refreshing)
		}
	}
}

func autonomous(ctx context.Context, _ io.Reader) error {
	return runDisk(ctx, os.Args[2:], os.Stdout)
}

func runDisk(ctx context.Context, args []string, output io.Writer) error {
	flags := flag.NewFlagSet("autonomous", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	addr := flags.String("listen", "127.0.0.1:8799", "loopback endpoint")
	dir := flags.String("accounts-dir", "accounts", "account directory")
	usage := flags.String("usage-dir", "usage", "usage directory")
	initDB := flags.Bool("init-ledger", false, "initialize an empty usage directory")
	if flags.Parse(args) != nil || flags.NArg() != 0 || *dir == "" || *usage == "" {
		return errors.New("usage: --autonomous --accounts-dir DIR --usage-dir DIR --listen 127.0.0.1:8799 [--init-ledger]")
	}
	host, _, err := net.SplitHostPort(*addr)
	if err != nil || !net.ParseIP(host).IsLoopback() {
		return errors.New("autonomous requires a loopback address")
	}
	accounts, e := filepath.Abs(*dir)
	dbDir, e2 := filepath.Abs(*usage)
	if e != nil || e2 != nil || !localDirectory(accounts) || !restoreClear(accounts) {
		return errDiskPolicy
	}
	listener, err := net.Listen("tcp", *addr)
	if err != nil {
		return errors.New("autonomous bind failed")
	}
	defer listener.Close()
	// Validate inputs before taking the ledger epoch.
	if _, err = readDiskPolicy(accounts); err != nil {
		return err
	}
	if *initDB {
		if err = os.MkdirAll(dbDir, 0700); err != nil {
			return errors.New("cannot create usage directory")
		}
		if err = ledger.InitializeEmpty(dbDir); err != nil {
			return errors.New("ledger initialization requires a new empty usage directory")
		}
	}
	if !localDirectory(dbDir) {
		return errors.New("invalid usage directory")
	}
	release, err := lockDiskGateway(dbDir)
	if err != nil {
		return errors.New("usage directory locked or inaccessible")
	}
	defer release()
	file := filepath.Join(dbDir, "ledger.sqlite3")
	if info, err := os.Lstat(file); err != nil || !info.Mode().IsRegular() {
		return errors.New("requires ledger.sqlite3")
	}
	var id [24]byte
	if _, err = rand.Read(id[:]); err != nil {
		return errors.New("random source unavailable")
	}
	epoch := hex.EncodeToString(id[:])
	g := newGateway(bootstrap{Epoch: epoch, Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat", "responses", "messages"}, DrainMS: 30000})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep, err = openDeep(file, epoch)
	if err != nil {
		return err
	}
	defer g.deep.store.Close()
	g.deep.standalone = true
	g.deep.resident = true
	w := diskWatcher{dir: accounts, engine: g.deep}
	if !w.reload(time.Now()) {
		return errDiskPolicy
	}
	c, cancel := context.WithCancel(ctx)
	stopped := make(chan struct{})
	go func() { defer close(stopped); w.watch(c) }()
	defer func() { cancel(); <-stopped }()
	handler := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Method == "GET" && r.URL.Path == "/health" {
			p := g.deep.policy.Load()
			healthy := p.current() && len(p.Accounts) > 0 && !g.deep.blocked.Load()
			rw.Header().Set("Content-Type", "application/json")
			if !healthy {
				rw.WriteHeader(503)
			}
			json.NewEncoder(rw).Encode(map[string]any{"ok": healthy, "engine": "go", "autonomous": true})
			return
		}
		if p := g.deep.policy.Load(); p == nil || len(p.Accounts) == 0 {
			nativeError(streamWriter{rw}, route(r.URL.Path), 503, false, "no local policy or eligible account")
			return
		}
		g.ServeHTTP(rw, r)
	})
	srv := http.Server{Handler: handler, ErrorLog: log.New(io.Discard, "", 0), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 2 * time.Minute, IdleTimeout: 90 * time.Second, DisableGeneralOptionsHandler: true}
	defer srv.Close()
	if json.NewEncoder(output).Encode(map[string]any{"ready": true, "listen_addr": listener.Addr().String(), "autonomous": true}) != nil {
		return errors.New("cannot report readiness")
	}
	done := make(chan error, 1)
	go func() { done <- srv.Serve(listener) }()
	select {
	case <-ctx.Done():
	case <-done:
		return errors.New("autonomous listener stopped")
	}
	g.beginDrain(0)
	drain, stop := context.WithTimeout(context.Background(), g.grace)
	defer stop()
	if err := srv.Shutdown(drain); err != nil {
		srv.Close()
		finished := make(chan struct{})
		go func() { g.active.Wait(); close(finished) }()
		select {
		case <-finished:
		case <-time.After(5 * time.Second):
		}
		return errors.New("drain timed out")
	}
	return nil
}
