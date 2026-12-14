"""Opt-in native routes. Python owns policy, leases and all SQLite writes."""
import base64
import hashlib
import io
import json
import secrets
import threading
import time
from http.client import HTTPMessage

import wb_ledger

ROUTES = {"/v1/chat/completions": "chat", "/v1/responses": "responses",
          "/v1/messages": "messages"}
TTL = 45


class _Decision(BaseException):
    """Leave the Python retry loop without being treated as a failed upstream."""

    def __init__(self, result):
        self.result = result


class Lease:
    def __init__(self, owner, msg, route):
        self.owner = owner
        self.p = owner.p
        self.rid = msg["request_id"]
        self.route = route
        self.lock = threading.Lock()
        self.token = secrets.token_hex(16)
        self.attempt = ""
        self.account = None
        self.seen = set()
        self.seq = 0
        self.closed = False
        self.cancelled = threading.Event()
        self.fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).digest()
        self.plan = None
        self.stream = bool(msg["body"].get("stream"))
        self.requested = msg["body"].get("model")
        options = msg["body"].get("stream_options") or {}
        self.include_usage = isinstance(options, dict) and bool(options.get("include_usage", True))

    def start(self, msg):
        p = self.p
        lease = self

        class Admission(p.Handler):
            # No socket and no public URL dispatch beyond the fixed allowlist.
            def __init__(self):
                self.command = "POST"
                self.path = msg["route"]
                self.client_address = (msg["client_ip"], 0)
                self.headers = HTTPMessage()
                self.key_entry = None
                self._native_cancelled = lease.cancelled
                self.request_version = "HTTP/1.1"
                for key, value in msg["headers"].items():
                    if key.lower() not in ("content-length", "transfer-encoding", "expect"):
                        self.headers[key] = value
                data = json.dumps(msg["body"], ensure_ascii=False).encode()
                self.headers["Content-Length"] = str(len(data))
                self.rfile = io.BytesIO(data)
                self.wfile = io.BytesIO()

            # Both rate-limit responders write directly to wfile, bypassing
            # _json. Keep their exact error envelope and Retry-After headers.
            def send_response(self, code, message=None):
                self.status = code
                self._json_extra_headers = {}

            def send_header(self, name, value):
                if name.lower() not in ("content-type", "content-length"):
                    self._json_extra_headers[name] = value

            def end_headers(self):
                pass

            def _json(self, code, obj):
                extra = dict(getattr(self, "_json_extra_headers", None) or {})
                raise _Decision(dict(decision="reject", status=code, body=obj,
                                     headers={k: str(v) for k, v in extra.items()}))

            def _request_realm(self, explicit=None):
                realm = super()._request_realm(explicit)
                if (realm or p.CURRENT_REALM) not in ("cn", "intl"):
                    raise _Decision(dict(decision="delegate"))
                return realm

            def _native_prepare(self, fp, meta, custom, unsupported):
                if unsupported:
                    raise _Decision(dict(decision="delegate"))
                lease.fp = dict(fp, request_id=lease.rid)
                lease.meta = meta or {}
                lease.custom = {name: True for name in (custom or ())}
                return lease.capture

        self.handler = Admission()
        try:
            self.handler.do_POST()
            if self.handler.wfile.tell():
                self.handler._json(self.handler.status, json.loads(self.handler.wfile.getvalue()))
        except _Decision as result:
            return result.result
        raise RuntimeError("missing admission decision")

    def capture(self, payload, session_key, account, model, effort, url, headers, data, head, idle):
        p, h = self.p, self.handler
        self.payload, self.session_key = payload, session_key
        acquired = False
        try:
            daily = int((h.key_entry or {}).get("daily_token_limit") or 0)
            if daily:
                used = (p.daily_usage_stats() or {}).get("keytokens", {}).get(h._key_id(), 0)
                if used >= daily * 1000000:
                    raise _Decision(dict(decision="reject", status=403,
                                         body={"error": {"message": "daily quota exceeded"}}))
            if (self.owner.stop.is_set() or self.owner.blocked or self.cancelled.is_set()
                    or not account.enabled or account.uid in self.seen or
                    p.identify_key(h._supplied_key()) != h.key_entry or
                    (not h.key_entry and p.auth_required()) or
                    p.key_credit_exhausted(h.key_entry, h._key_id())[0]):
                raise _Decision(dict(decision="reject", status=403,
                                     body={"error": {"message": "authorization changed"}}))
            upstream = dict(url=url, headers=headers, body_b64=base64.b64encode(data).decode(),
                            body_encoding=headers.get("Content-Encoding", "identity"),
                            account_uid=account.uid, proxy=account.proxy or "",
                            header_timeout_ms=int(head * 1000),
                            idle_timeout_ms=int(p.wb_settings.stream_idle_timeout(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000),
                            body_timeout_ms=int(p.wb_settings.body_timeout_seconds(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000))
            attempt = secrets.token_hex(12)
            result = dict(decision="native", route_kind=self.route, request_id=self.rid,
                          lease_id=self.token, attempt_id=attempt, lease_ttl_ms=TTL*1000,
                          key_id=h._key_id(), realm=account.realm, model=model,
                          billed_model=model, echo_model=p.client_facing_model(h, model),
                          effort=effort, stream=self.stream, upstream=upstream,
                          plan=dict(include_usage=self.include_usage,
                                    response_meta=self.meta, custom_names=self.custom))
            if len(json.dumps(result).encode()) > 2*1024*1024:
                raise _Decision(dict(decision="delegate"))
            if not self.account:
                if not self.owner.db.hybrid_begin(self.rid, self.owner.epoch):
                    raise _Decision(dict(decision="reject", status=409,
                                         body={"error": {"message": "duplicate request"}}))
            else:
                p.account_slot_release(self.account)
            self.account, self.model, self.effort = account, model, effort
            self.seen.add(account.uid)
            self.attempt = attempt
            self.seq = 0
            self.deadline = time.monotonic() + TTL
            self.plan = result
            acquired = h._native_held = True
            raise _Decision(result)
        except _Decision:
            raise
        except Exception:
            raise _Decision(dict(decision="reject", status=503,
                                 body={"error": {"message": "admission unavailable"}}))
        finally:
            if not acquired:
                p.account_slot_release(account)

    def retry(self, msg):
        if (msg.get("first_content_emitted") is not False or
                msg.get("first_chunk_emitted") is not False or
                msg.get("http_status") not in (429, 500, 502, 503, 504) or
                len(self.seen) >= 2):
            return dict(decision="stop")
        try:
            self.p.open_upstream(self.payload, target_realm=self.account.realm,
                                 session_key=self.session_key, extra_exclude=self.seen,
                                 native_prepare=self.capture,
                                 **self.p.key_open_kwargs(self.handler.key_entry))
        except _Decision as result:
            if result.result["decision"] == "native":
                return result.result
        except Exception:
            pass
        return dict(decision="stop")

    def release(self):
        if self.closed:
            return
        self.closed = True
        p = self.p
        p.account_slot_release(self.account)
        p._live_usage.chat_delta(-1)
        p._chat_slots.release()
        p._release_key_slot(self.handler.key_entry)
        with self.owner.lock:
            self.owner.live.pop(self.rid, None)

    def abandon(self):
        self.owner.blocked = True
        try:
            self.owner.db.hybrid_unresolved(self.rid, self.owner.epoch)
        finally:
            self.release()

    def finish(self, msg, digest):
        outcome = msg["outcome"]
        if outcome == "unresolved":
            self.abandon()
            return "unresolved"
        if outcome not in ("completed", "failed", "upstream_aborted", "client_aborted"):
            return "conflict"
        p = self.p
        row = p.record_usage(self.model, msg.get("usage"), stream=self.stream,
                             elapsed_ms=msg.get("elapsed_ms"), ttft_ms=msg.get("ttft_ms"),
                             gen_ms=msg.get("gen_ms"), fp=self.fp, account=self.account.uid,
                             outcome=outcome, key=self.handler._key_id(), effort=self.effort,
                             requested_model=self.requested, realm=self.account.realm,
                             request_id=self.rid, status=msg.get("status"),
                             auto_retry=len(self.seen) > 1, build_only=True)
        if outcome != "completed":
            row["error"] = True
        status = self.owner.db.hybrid_commit(self.rid, self.owner.epoch, digest, row)
        if status in ("committed", "already_committed"):
            try:
                if status == "committed":
                    if row.get("credit"):
                        self.account.consume_credit(row["credit"])
                    p._after_usage_commit(row)
                    if outcome == "completed":
                        self.account.note_success(model=self.model)
                        p.reset_switch_counter(self.account, self.model)
            finally:
                self.release()
        return status


class Native:
    def __init__(self, proxy, epoch, routes):
        self.p, self.epoch, self.routes = proxy, epoch, routes
        self.db = wb_ledger.store(proxy.USAGE_LOG)
        self.db.hybrid_recover(epoch)
        self.blocked = bool(self.db.hybrid_counts()["unresolved"])
        self.lock = threading.Lock()
        self.live = {}
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.reap, daemon=True)
        self.worker.start()

    def reap(self):
        while True:
            stopping = self.stop.wait(1)
            with self.lock:
                leases = list(self.live.values())
            for lease in leases:
                with lease.lock:
                    if lease.account and not lease.closed and (stopping or time.monotonic() >= lease.deadline):
                        try:
                            lease.abandon()
                        except Exception:
                            self.p.log("hybrid lease recovery pending", level="ERROR")
            if stopping:
                return

    def close(self):
        self.stop.set()
        self.worker.join(5)
        self.db.hybrid_close()

    def prepare(self, msg):
        import wb_webgateway
        route = ROUTES.get(msg.get("route"))
        body = msg["body"]
        if (route not in self.routes or msg.get("method") != "POST" or
                wb_webgateway.is_web_model(str(body.get("model") or "").strip()) or
                body.get("previous_response_id") or
                any(isinstance(t, dict) and str(t.get("type")).startswith("web_")
                    for t in body.get("tools") or [])):
            return dict(decision="delegate")
        lease = Lease(self, msg, route)
        with self.lock:
            if self.blocked or self.stop.is_set():
                return dict(decision="reject", status=503,
                            body={"error": {"message": "settlement unavailable"}})
            original = self.live.setdefault(lease.rid, lease)
        if original is not lease:
            with original.lock:
                if (original.fingerprint == lease.fingerprint and original.plan and
                        not original.closed and len(original.seen) == 1 and
                        time.monotonic() < original.deadline):
                    return original.plan
                return dict(decision="reject", status=409,
                            body={"error": {"message": "duplicate request"}})
        with lease.lock:
            try:
                return lease.start(msg)
            finally:
                if not lease.account:
                    with self.lock:
                        self.live.pop(lease.rid, None)

    def rpc(self, op, msg):
        rid = msg["request_id"]
        if op == "prepare":
            return 200, self.prepare(msg)
        if op == "finish":
            if msg.get("sub_seq") != 0 or msg.get("gateway_event_id") != rid + ":0":
                return 409, dict(status="conflict")
            digest = hashlib.sha256(json.dumps(msg, sort_keys=True, allow_nan=False).encode()).hexdigest()
        with self.lock:
            lease = self.live.get(rid)
        if lease:
            before_send = op == "cancel" and not msg.get("lease_id") and not msg.get("attempt_id")
            if before_send:
                lease.cancelled.set()
            with lease.lock:
                if not lease.closed and lease.account:
                    if before_send:
                        # The Go caller never received an executable plan.
                        cancelled = dict(outcome="client_aborted", status=499, usage={})
                        lease.finish(cancelled, hashlib.sha256((rid + ":cancel").encode()).hexdigest())
                        return 200, dict(ok=True)
                    if (msg.get("lease_id") != lease.token or msg.get("attempt_id") != lease.attempt
                            or time.monotonic() >= lease.deadline):
                        return 409, dict(status="conflict")
                    if op == "renew":
                        if msg["seq"] <= lease.seq:
                            return 409, dict(ok=False)
                        lease.seq = msg["seq"]
                        lease.deadline = time.monotonic() + TTL
                        return 200, dict(ok=True)
                    if op == "retry_decision":
                        return 200, lease.retry(msg)
                    if op == "cancel":
                        lease.abandon()
                        return 200, dict(ok=True)
                    try:
                        status = lease.finish(msg, digest)
                    except Exception:
                        if not lease.closed:
                            self.blocked = True
                            # Leave a bounded window for replays of a transient failure.
                            lease.deadline = min(lease.deadline, time.monotonic() + 4)
                        raise
                else:
                    lease = None
        if op == "finish":
            if not lease:
                status = self.db.hybrid_check(rid, digest) or "conflict"
            if status == "conflict":
                self.p.log("hybrid settlement conflict", level="ERROR")
            return (409 if status == "conflict" else 200), dict(
                status=status, gateway_event_id=rid + ":0")
        return (200, dict(ok=True)) if op == "cancel" else (409, dict(ok=False))
