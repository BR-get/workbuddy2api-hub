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
	"sync"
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
	return scanRevision(dir, nil)
}

type diskEntry struct {
	info   os.FileInfo
	digest [32]byte
}

func scanRevision(dir string, cache map[string]diskEntry) ([32]byte, error) {
	var rev [32]byte
	if !localDirectory(dir) || !restoreClear(dir) {
		return rev, errDiskPolicy
	}
	h := sha256.New()
	seen := map[string]bool{}
	for _, sub := range []string{"", "raccoon", "codearts"} {
		base := filepath.Join(dir, sub)
		if _, e := os.Lstat(base); sub != "" && os.IsNotExist(e) {
			continue
		}
		if !localDirectory(base) {
			return rev, errDiskPolicy
		}
		files, err := os.ReadDir(base)
		if err != nil {
			return rev, errDiskPolicy
		}

		for _, f := range files {
			if !strings.HasSuffix(f.Name(), ".json") {
				continue
			}
			file := filepath.Join(base, f.Name())
			seen[file] = true
			info, e := f.Info()
			if e != nil || !info.Mode().IsRegular() {
				return rev, errDiskPolicy
			}
			prev := cache[file]
			data := prev.digest
			if prev.info == nil || !os.SameFile(info, prev.info) || info.Size() != prev.info.Size() || !info.ModTime().Equal(prev.info.ModTime()) {
				b, ok := localRead(file)
				if !ok {
					return rev, errDiskPolicy
				}
				data = sha256.Sum256(b)
				if cache != nil {
					cache[file] = diskEntry{info, data}
				}
			}
			name := sha256.Sum256([]byte(filepath.Join(sub, f.Name())))
			h.Write(name[:])
			h.Write(data[:])
		}
	}
	for f := range cache {
		if !seen[f] {
			delete(cache, f)
		}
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
	// Resolve concurrency once, after diskAccounts has excluded disabled,
	// expired and otherwise unavailable accounts from the policy.
	if p.localLimits(raw) != nil || diskAccounts(dir, raw, p) != nil {
		return nil, errDiskPolicy
	}
	if err := diskSettings(raw, p); err != nil {
		return nil, err
	}
	if diskMedia(dir, raw, p) != nil || diskProviders(dir, raw, p) != nil {
		return nil, errDiskPolicy
	}
	// This policy has no supervisor lease. Quotas roll over at local midnight.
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
	mu       sync.Mutex
	dir      string
	engine   *deepEngine
	revision [32]byte
	next     time.Time
	cache    map[string]diskEntry
}

func (w *diskWatcher) reload(now time.Time) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.reloadLocked(now)
}
func (w *diskWatcher) reloadLocked(now time.Time) bool {
	if w.cache == nil || !now.Before(w.next) {
		w.cache = make(map[string]diskEntry)
	}
	before, err := scanRevision(w.dir, w.cache)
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
		policy := w.engine.policy.Load()
		if policy == nil {
			continue
		}
		if uid := w.engine.renewDue(policy, now.Unix()); uid != "" {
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
	panel := flags.Bool("panel", false, "supervise a local Python management worker")
	python := flags.String("python", "python", "Python executable")
	root := flags.String("app-dir", ".", "application directory")
	lan := flags.Bool("lan", false, "allow explicit wildcard binding")
	initDB := flags.Bool("init-ledger", false, "initialize an empty usage directory")
	if flags.Parse(args) != nil || flags.NArg() != 0 || *dir == "" || *usage == "" {
		return errors.New("usage: --autonomous --accounts-dir DIR --usage-dir DIR --listen 127.0.0.1:8799 [--init-ledger]")
	}
	host, _, err := net.SplitHostPort(*addr)
	if err != nil || (!net.ParseIP(host).IsLoopback() && !(host == "0.0.0.0" && *lan)) {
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
	// A fresh managed installation gets a random key. Never overwrite an
	// existing or broken policy, even during concurrent startup.
	if *panel {
		file := filepath.Join(accounts, "settings.json")
		if _, e := os.Lstat(file); os.IsNotExist(e) {
			var secret [24]byte
			if _, e := rand.Read(secret[:]); e != nil {
				return errDiskPolicy
			}
			f, e := os.OpenFile(file, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
			if e != nil {
				return errDiskPolicy
			}
			e = json.NewEncoder(f).Encode(map[string]string{"launcher_key": "wb-" + hex.EncodeToString(secret[:]), "usage_storage": "sqlite"})
			if f.Close() != nil || e != nil {
				return errDiskPolicy
			}
		}
	}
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
	var key [32]byte
	if _, err = rand.Read(key[:]); err != nil {
		return errors.New("random source unavailable")
	}
	g := newGateway(bootstrap{Epoch: epoch, Token: hex.EncodeToString(key[:]), Listen: listener.Addr().String(), Resident: true, LedgerPath: file, Version: version, Major: major, Minor: minor, Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat", "responses", "messages"}, DrainMS: 30000})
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
	defer cancel()
	if *panel {
		appDir, err := filepath.Abs(*root)
		if err != nil {
			return errors.New("invalid application directory")
		}
		g.panel = &managedPanel{root: appDir, python: *python, accounts: accounts, usage: dbDir, watcher: &w, restart: make(chan struct{}, 1)}
		closePanel, e := g.panel.start(c, g)
		if e != nil {
			cancel()
			return e
		}
		defer closePanel()
	}
	stopped := make(chan struct{})
	go func() { defer close(stopped); w.watch(c) }()
	defer func() { cancel(); <-stopped }()
	handler := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Method == "GET" && r.URL.Path == "/health" {
			p := g.deep.policy.Load()
			healthy := p.current() && (len(p.Accounts) > 0 || g.panel != nil) && !g.deep.blocked.Load()
			rw.Header().Set("Content-Type", "application/json")
			if !healthy {
				rw.WriteHeader(503)
			}
			json.NewEncoder(rw).Encode(map[string]any{"ok": healthy, "engine": "go", "autonomous": true, "panel": g.panel != nil && g.panel.peer.Load() != nil})
			return
		}
		if g.panel != nil && (panelPath(r.URL.Path) || panelCatalog(r)) {
			g.panel.serve(rw, r)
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
	case <-g.stop:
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
