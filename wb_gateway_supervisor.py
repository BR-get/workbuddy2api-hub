# -*- coding: utf-8 -*-
"""Python supervisor for the optional Go data-plane gateway (wb-gateway).

Python remains the sole launcher, PID-1/process supervisor, management plane,
and ledger authority. The default engine is 'python', which never imports or
launches wb-gateway. Only when --gateway-engine=go, WB_GATEWAY_ENGINE=go, or
settings.gateway_engine='go' is set (and SQLite primary storage is active) does
serve_hybrid() start an internal loopback Handler and supervise wb-gateway on
the public host:port.
"""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import wb_ledger
import wb_settings


PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
DEFAULT_READY_TIMEOUT = 15.0
DEFAULT_DRAIN_TIMEOUT = 30.0


def resolve_engine(args, accounts_dir):
    """Resolve effective engine: CLI > WB_GATEWAY_ENGINE > settings.json > 'python'."""
    cli_val = getattr(args, "gateway_engine", None)
    if cli_val:
        val = str(cli_val).strip().lower()
        if val in wb_settings.GATEWAY_ENGINE_VALUES:
            return val
    env_val = (os.environ.get("WB_GATEWAY_ENGINE") or "").strip().lower()
    if env_val in wb_settings.GATEWAY_ENGINE_VALUES:
        return env_val
    if accounts_dir:
        try:
            return wb_settings.gateway_engine(accounts_dir)
        except Exception:
            pass
    return "python"


def resolve_native_routes(args, accounts_dir):
    """Resolve native routes: CLI > WB_GATEWAY_NATIVE_ROUTES > settings.json > []."""
    raw = getattr(args, "gateway_native_routes", None)
    if raw is None:
        env_raw = os.environ.get("WB_GATEWAY_NATIVE_ROUTES")
        if env_raw is not None:
            raw = env_raw
    if raw is not None:
        out = []
        items = raw.split(",") if isinstance(raw, str) else list(raw)
        for item in items:
            name = str(item or "").strip().lower()
            if name in wb_settings.GATEWAY_NATIVE_ROUTE_VALUES and name not in out:
                out.append(name)
        return out
    if accounts_dir:
        try:
            return wb_settings.gateway_native_routes(accounts_dir)
        except Exception:
            pass
    return []


def locate_gateway_binary(root_dir=None):
    """Find wb-gateway executable or return '' when absent."""
    env_bin = (os.environ.get("WB_GATEWAY_BIN") or "").strip()
    if env_bin:
        return env_bin if os.path.isfile(env_bin) else ""
    base = root_dir or os.path.dirname(os.path.abspath(__file__))
    exe_name = "wb-gateway.exe" if os.name == "nt" else "wb-gateway"
    candidates = (
        os.path.join(base, "bin", exe_name),
        os.path.join(base, "tools", "wb-gateway", "bin", exe_name),
        os.path.join(base, exe_name),
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    found = shutil.which(exe_name)
    return found or ""


def _preflight_public_port(host, port):
    """Fail fast if public host:port is unavailable or rejectable before spawn."""
    family = socket.AF_INET6 if ":" in host and host != "0.0.0.0" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, int(port)))


class HybridSupervisor(object):
    """Lifecycle controller managing internal Python server + Go child."""

    def __init__(self, args, proxy_mod, binary_path, native_routes):
        self.args = args
        self.proxy = proxy_mod
        self.binary_path = binary_path
        self.native_routes = list(native_routes)
        self.ipc_token = secrets.token_urlsafe(32)
        self.epoch = secrets.token_hex(16)
        self.internal_server = None
        self.control = None
        self.proc = None
        self._stop_event = threading.Event()
        self._drain_started = False
        self._drain_lock = threading.Lock()

    def _call_go_drain(self, timeout_sec):
        admin_url = self.control.go_admin_url if self.control else ""
        if not admin_url:
            return
        req = urllib.request.Request(
            admin_url.rstrip("/") + "/drain",
            data=json.dumps({
                "epoch": self.epoch,
                "timeout_ms": int(max(1.0, timeout_sec) * 1000),
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-WB-Internal-Token": self.ipc_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=max(2.0, timeout_sec + 1.0)) as resp:
                resp.read()
        except Exception:
            pass

    def shutdown(self, timeout_sec=DEFAULT_DRAIN_TIMEOUT):
        with self._drain_lock:
            if self._drain_started:
                return
            self._drain_started = True
        self._stop_event.set()
        if self.control is not None:
            self.control.begin_drain()
        self._call_go_drain(min(timeout_sec, 10.0))
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            deadline = time.monotonic() + timeout_sec
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
        if self.control is not None:
            self.control.stop_watchdog()
        srv = self.internal_server
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass

    def serve(self):
        proxy = self.proxy
        args = self.args
        _preflight_public_port(args.host, args.port)

        import wb_gateway_control
        self.control = wb_gateway_control.GatewayControl(
            proxy,
            epoch=self.epoch,
            native_routes=self.native_routes,
            requested_engine="go",
        )

        # Start loopback-only internal HTTP server before spawning Go.
        self.internal_server = proxy.GatewayServer(("127.0.0.1", 0), proxy.Handler)
        internal_port = int(self.internal_server.server_address[1])
        internal_url = f"http://127.0.0.1:{internal_port}"

        proxy._HYBRID_IPC_TOKEN = self.ipc_token
        proxy._HYBRID_CONTROL = self.control
        proxy._HYBRID_SUPERVISOR = self

        srv_thread = threading.Thread(
            target=self.internal_server.serve_forever,
            name="hybrid-internal-http",
            daemon=True,
        )
        srv_thread.start()

        proxy.USAGE_BOARD = proxy._start_usage_board()
        proxy._start_usage_warmup()
        self.control.start_watchdog()

        bootstrap = {
            "protocol_major": PROTOCOL_MAJOR,
            "protocol_minor": PROTOCOL_MINOR,
            "epoch": self.epoch,
            "ipc_token": self.ipc_token,
            "internal_url": internal_url,
            "listen_addr": f"{args.host}:{int(args.port)}",
            "native_routes": self.native_routes,
            "drain_timeout_ms": int(DEFAULT_DRAIN_TIMEOUT * 1000),
            "version": proxy.running_version(),
        }
        try:
            self.proc = subprocess.Popen(
                [self.binary_path],
                stdin=subprocess.PIPE,
                stdout=sys.stdout,
                stderr=sys.stderr,
            )
            self.proc.stdin.write((json.dumps(bootstrap) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except Exception as exc:
            proxy.log(f"[ERROR] failed to launch wb-gateway ({self.binary_path}): {exc}", level="ERROR")
            self.shutdown(timeout_sec=2.0)
            raise SystemExit(1)

        ready_timeout = float(os.environ.get("WB_GATEWAY_READY_TIMEOUT", str(DEFAULT_READY_TIMEOUT)) or DEFAULT_READY_TIMEOUT)
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if self.control.ready_event.is_set():
                break
            if self.proc.poll() is not None:
                proxy.log(
                    f"[ERROR] wb-gateway exited before ready (code={self.proc.returncode}); check config/port",
                    level="ERROR",
                )
                self.shutdown(timeout_sec=2.0)
                raise SystemExit(1)
            time.sleep(0.02)

        if not self.control.ready_event.is_set():
            proxy.log(f"[ERROR] wb-gateway ready handshake timed out after {ready_timeout:.1f}s", level="ERROR")
            self.shutdown(timeout_sec=2.0)
            raise SystemExit(1)

        if proxy.auth_required():
            _panel_keys = [k for k in proxy.configured_keys() if k.get("enabled")]
            _key_state = ("on (%d key(s) from the panel)" % len(_panel_keys)) if _panel_keys else "on (--api-key)"
        else:
            _key_state = "off"
        proxy.log(f"listening  : http://{args.host}:{args.port}/v1  (engine: go, native={self.native_routes or ['passthrough']}, api key: {_key_state})")
        proxy.log(f"dashboard  : http://{args.host}:{args.port}/")

        try:
            while not self._stop_event.is_set():
                rc = self.proc.poll()
                if rc is not None:
                    if not self._drain_started:
                        proxy.log(f"[ERROR] wb-gateway exited unexpectedly (code={rc})", level="ERROR")
                    break
                self._stop_event.wait(0.25)
        except KeyboardInterrupt:
            proxy.log("bye")
        finally:
            self.shutdown()
            if proxy.USAGE_BOARD is not None:
                proxy.USAGE_BOARD.close()
                proxy.USAGE_BOARD = None
            with proxy._USAGE_DB_LOCK:
                proxy._USAGE_UPGRADE_BYTES = 0
                if proxy.USAGE_DB is not None:
                    proxy.USAGE_DB.close()
                    proxy.USAGE_DB = wb_ledger.CURRENT = None
            try:
                self.internal_server.server_close()
            except Exception:
                pass
            proxy._HYBRID_SUPERVISOR = None
            proxy._HYBRID_CONTROL = None
            proxy._HYBRID_IPC_TOKEN = ""


def serve_hybrid(args, proxy_mod):
    """Run hybrid Go ingress + Python supervisor, or safely fall back / fail."""
    native_routes = resolve_native_routes(args, proxy_mod.ACCOUNTS_DIR)
    fallback_py = os.environ.get("WB_GATEWAY_FALLBACK_PYTHON", "").strip().lower() in ("1", "true", "yes", "on")

    # Go native data plane is strictly restricted to SQLite primary ledger mode.
    if native_routes and wb_ledger.store(proxy_mod.USAGE_LOG) is None:
        proxy_mod.log(
            "hybrid notice: SQLite primary ledger is not active; continuing with Python engine without silent migration",
            level="WARN",
        )
        return proxy_mod._serve_forever_python(args)

    binary = locate_gateway_binary(os.path.dirname(os.path.abspath(proxy_mod.__file__)))
    if not binary:
        msg = "wb-gateway binary not found (build tools/wb-gateway or set WB_GATEWAY_BIN)"
        if fallback_py:
            proxy_mod.log(f"[WARN] {msg}; falling back to Python engine", level="WARN")
            return proxy_mod._serve_forever_python(args)
        print(f"\n  [ERROR] {msg}\n  Fix: build wb-gateway or set --gateway-engine python / WB_GATEWAY_ENGINE=python\n")
        raise SystemExit(1)

    sup = HybridSupervisor(args, proxy_mod, binary, native_routes)
    return sup.serve()
