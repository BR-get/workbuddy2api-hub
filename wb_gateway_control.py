# -*- coding: utf-8 -*-
"""Python control-plane RPC handler for Go data-plane (M1 ready, M2/M3 expanded)."""
import json
import threading
import time


PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0


class GatewayControl(object):
    """Single-authority control plane for the hybrid Go/Python gateway."""

    def __init__(self, proxy_mod, epoch, native_routes=None, requested_engine="go"):
        self.proxy = proxy_mod
        self.epoch = str(epoch)
        self.native_routes = list(native_routes or [])
        self.requested_engine = requested_engine
        self.go_version = ""
        self.go_admin_url = ""
        self.capabilities = []
        self.draining = False
        self.ready_event = threading.Event()
        self._lock = threading.RLock()
        self.hits = {
            "native": {},
            "delegate": {},
            "reject": {},
        }

    def start_watchdog(self):
        pass

    def stop_watchdog(self):
        pass

    def begin_drain(self):
        with self._lock:
            self.draining = True

    def record_route_hit(self, bucket, route):
        with self._lock:
            m = self.hits.setdefault(bucket, {})
            m[route] = m.get(route, 0) + 1

    def handle(self, method, path, handler):
        if path == "/_internal/gateway/hello" and method == "GET":
            return handler._json(200, {
                "ok": True,
                "protocol_major": PROTOCOL_MAJOR,
                "protocol_minor": PROTOCOL_MINOR,
                "epoch": self.epoch,
                "native_routes": self.native_routes,
                "version": self.proxy.running_version(),
            })

        if path == "/_internal/gateway/status" and method == "GET":
            with self._lock:
                return handler._json(200, {
                    "ok": True,
                    "epoch": self.epoch,
                    "requested_engine": self.requested_engine,
                    "active_engine": "go" if self.ready_event.is_set() else "starting",
                    "go_version": self.go_version,
                    "native_routes": list(self.native_routes),
                    "draining": self.draining,
                    "pending_settlements": 0,
                    "hits": {k: dict(v) for k, v in self.hits.items()},
                })

        if method != "POST":
            return handler._error(404, "not found", "invalid_request_error")

        payload = handler._payload_or_error()
        if payload is None:
            return

        if payload.get("epoch") and str(payload.get("epoch")) != self.epoch:
            return handler._error(409, "epoch mismatch", "conflict")

        if path == "/_internal/gateway/ready":
            if int(payload.get("protocol_major") or 0) != PROTOCOL_MAJOR:
                return handler._error(409, "unsupported protocol_major", "conflict")
            with self._lock:
                self.go_version = str(payload.get("version") or "")
                self.go_admin_url = str(payload.get("admin_url") or "")
                self.capabilities = list(payload.get("capabilities") or [])
                self.ready_event.set()
            return handler._json(200, {"ok": True, "epoch": self.epoch})

        if path == "/_internal/gateway/prepare":
            # M1 passthrough default: delegate unless M2/M3 native handler enabled
            route = str(payload.get("route") or "")
            self.record_route_hit("delegate", route)
            return handler._json(200, {"decision": "delegate", "reason": "m1_passthrough"})

        if path == "/_internal/gateway/drain":
            self.begin_drain()
            return handler._json(200, {"ok": True, "draining": True, "pending": 0})

        return handler._error(404, "unknown internal control endpoint", "invalid_request_error")
