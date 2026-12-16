# -*- coding: utf-8 -*-
"""wb_schlen_plugin.py — minimal plugin mode for Schlen Terminal.

When ``SCHLEN_PLUGIN_MODE=1`` is set by the plugin host, the upstream large
dashboard and its panel-password gate are disabled.  Only inference endpoints
(``/v1/*``, ``/mcp``), health endpoints and a tiny password-free WebView
management page at ``/manage`` remain reachable.  Credentials stay in the
plugin's private ``accounts/`` directory and are never rendered by this page.
"""

import json
import os

PLUGIN_ID = "top.schlen.plugin.wbproxy"
PLUGIN_NAME = "wb-proxy"
PLUGIN_VERSION = "2.6.1-schlen.1"
MANIFEST_FILE = "schlen-plugin.json"
PANEL_FILE = "wb_schlen_panel.html"

PLUGIN_MANIFEST = {
    "schemaVersion": 1,
    "id": PLUGIN_ID,
    "name": PLUGIN_NAME,
    "version": PLUGIN_VERSION,
    "kind": "linux-service",
    "description": "WorkBuddy2API-Hub minimal Schlen plugin (OpenAI-compatible gateway + prompt hook)",
    "license": "MIT",
    "source": "https://github.com/BR-get/workbuddy2api-hub",
    "capabilities": ["network", "provider-registry", "instance-network"],
    "runtime": {
        "type": "python",
        "entry": "wb_proxy.py",
        "args": ["--port", "${PORT}"],
        "defaultPort": 8788,
        "healthPath": "/health",
        "env": {"SCHLEN_PLUGIN_MODE": "1"},
    },
    "management": {
        "type": "webview",
        "path": "/manage",
        "port": 8788,
        "public": False,
    },
    "promptHook": {"defaultProfile": "workbuddy_identity_default"},
    "provider": {
        "id": "wb-proxy",
        "displayName": "WorkBuddy Gateway",
        "baseUrl": "http://127.0.0.1:${PORT}/v1",
        "envVar": "WB_PROXY_API_KEY",
        "defaultModel": "deepseek-v4.1-flash",
        "models": ["deepseek-v4.1-flash", "deepseek-v4.1-flash-sg"],
        "apiKeyRef": "provider:wb-proxy",
    },
}

_TRUTHY = ("1", "true", "yes", "on")


def plugin_mode_enabled():
    return str(os.environ.get("SCHLEN_PLUGIN_MODE", "")).strip().lower() in _TRUTHY


def manifest():
    return dict(PLUGIN_MANIFEST)


def _normalize(path):
    return str(path or "").split("?", 1)[0] or "/"


def is_plugin_get_allowed(path):
    """Allowed GET routes in plugin mode (no dashboard/password endpoints)."""
    p = _normalize(path)
    if p in ("/manage", "/", "/schlen/status", "/schlen/accounts", "/schlen/snapshot", "/schlen/login/poll", "/favicon.ico"):
        return True
    if p in ("/health", "/healthz", "/realm"):
        return True
    if p == "/models" or p.startswith("/v1/"):
        return True
    if p.startswith("/oauth/") or p.startswith("/auth/"):
        return True
    return False


def is_plugin_post_allowed(path):
    """Allowed POST routes in plugin mode (inference and auth callbacks only)."""
    p = _normalize(path)
    if p.startswith("/v1/"):
        return True
    return p in ("/mcp", "/oauth/callback", "/auth/callback", "/schlen/login/start", "/schlen/login/cancel")


def _read_panel():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), PANEL_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return (
            "<!doctype html><html><body><h1>wb-proxy</h1>"
            "<p>Schlen plugin management page is unavailable.</p></body></html>"
        )


def send_panel(handler):
    data = _read_panel().encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def send_status(handler):
    payload = {
        "plugin": manifest(),
        "mode": "schlen-plugin",
        "managementPath": "/manage",
        "healthPath": "/health",
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)
