"""T020/T021: real Native RPC and disposable SQLite, no HTTP or account data."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import wb_gateway_native as native
import wb_ledger


class NativeLeases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wb-native-leases-")
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        wb_ledger.convert(root)
        self.db = wb_ledger.Ledger(root, lambda row: "cn")
        self.addCleanup(self.db.close)
        self.account = Mock(uid="synthetic", realm="cn", proxy="", enabled=True)
        self.key = {"id": "fixture", "daily_token_limit": 0}
        self.proxy = p = Mock(USAGE_LOG=self.db.path, ACCOUNTS_DIR=root)
        p.identify_key.return_value = self.key
        p.auth_required.return_value = True
        p.daily_usage_stats.return_value = {"keytokens": {}}
        p.key_credit_exhausted.return_value = (False, None)
        p.client_facing_model.return_value = "mock"
        p.wb_settings.stream_idle_timeout.return_value = 30
        p.wb_settings.body_timeout_seconds.return_value = 30
        p.record_usage.side_effect = self.build_row
        self.released = threading.Event()
        p._release_key_slot.side_effect = lambda key: self.released.set()

        # Replace only HTTP admission and account selection. Lease.capture writes
        # the actual intent, and Native owns all renew/finish/reap decisions.
        class Handler:
            def do_POST(handler):
                handler.key_entry = self.key
                p.admitted()
                capture = handler._native_prepare({}, None, None, False)
                capture(json.load(handler.rfile), None, self.account, "mock", "",
                        "http://127.0.0.1:1/unused", {}, b"{}", 10, 30)

            def _supplied_key(handler):
                return "synthetic"

            def _key_id(handler):
                return self.key["id"]

        p.Handler = Handler
        self.control = self.start_control("first")
        self.request = dict(epoch="first", request_id="req", method="POST",
                            route="/v1/chat/completions", client_ip="127.0.0.1",
                            headers={}, body=dict(model="mock", stream=True))

    def start_control(self, epoch):
        with patch.object(wb_ledger, "store", return_value=self.db):
            control = native.Native(self.proxy, epoch, ["chat"])
        self.addCleanup(control.close)
        return control

    def build_row(self, model, usage, **kwargs):
        self.assertTrue(kwargs["build_only"])
        return dict(at=1700000000, model=model, realm=kwargs["realm"],
                    account=kwargs["account"], key=kwargs["key"],
                    outcome=kwargs["outcome"], status=kwargs["status"],
                    **(usage or {"usage_missing": True}))

    def prepare(self):
        code, plan = self.control.rpc("prepare", self.request)
        self.assertEqual((code, plan["decision"]), (200, "native"))
        self.assertEqual(self.db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.identity = dict(epoch="first", request_id="req", lease_id=plan["lease_id"],
                             attempt_id=plan["attempt_id"])
        self.finish = dict(self.identity, outcome="completed", status=200, sub_seq=0,
                           gateway_event_id="req:0", elapsed_ms=12,
                           usage=dict(prompt_tokens=4, completion_tokens=3,
                                      total_tokens=7, credit=0.125))
        return plan

    def rows(self):
        with self.db.open("rb", None) as stream:
            return [json.loads(line) for line in stream.read().splitlines()]

    def assert_released(self):
        self.assertFalse(self.control.live)
        self.proxy.account_slot_release.assert_called_once_with(self.account)
        self.proxy._live_usage.chat_delta.assert_called_once_with(-1)
        self.proxy._chat_slots.release.assert_called_once_with()
        self.proxy._release_key_slot.assert_called_once_with(self.key)

    def assert_settled_once(self):
        self.assert_released()
        self.assertEqual(self.db.hybrid_counts(), dict(pending=0, unresolved=0))
        row, = self.rows()
        self.assertEqual((row["request_id"], row["gateway_event_id"], row["total_tokens"],
                          row["credit"]), ("req", "req:0", 7, 0.125))
        self.proxy._after_usage_commit.assert_called_once()
        self.account.consume_credit.assert_called_once_with(0.125)
        self.account.note_success.assert_called_once_with(model="mock")

    def assert_unknown(self):
        self.assertEqual(self.db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.assertEqual(self.rows(), [])
        self.account.consume_credit.assert_not_called()
        self.proxy._after_usage_commit.assert_not_called()
        with self.db.connect() as cx:
            data, = cx.execute("SELECT data FROM extra WHERE name='hybrid_unresolved'").fetchone()
        marker = json.loads(data)
        self.assertEqual((marker["request_id"], marker["epoch"]), ("req", "first"))

    def test_disabled_account_cannot_acquire_lease(self):
        self.account.enabled = False
        _, reply = self.control.rpc("prepare", self.request)
        self.assertEqual((reply["decision"], reply["status"]), ("reject", 403))
        self.assertFalse(self.control.live)
        self.assertEqual(self.db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.proxy.account_slot_release.assert_called_once_with(self.account)
        self.assertEqual(self.rows(), [])

    def test_t020_prepare_ack_lost(self):
        original = self.prepare()
        code, replay = self.control.rpc("prepare", dict(self.request))
        self.proxy.admitted.assert_called_once()
        self.assertEqual(self.db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.assertEqual((code, replay["decision"]), (200, "native"))
        self.assertEqual(replay, original)
        altered = dict(self.request, body=dict(self.request["body"], model="other"))
        _, conflict = self.control.rpc("prepare", altered)
        self.assertEqual((conflict["decision"], conflict["status"]), ("reject", 409))
        self.proxy.admitted.assert_called_once()
        self.control.rpc("finish", self.finish)
        self.assert_settled_once()

    def test_t020_finish_ack_lost_and_conflicting_replay(self):
        self.prepare()
        self.control.rpc("finish", self.finish)  # Caller never receives the ACK.
        reordered = dict(reversed(list(self.finish.items())))
        self.assertEqual(self.control.rpc("finish", reordered),
                         (200, dict(status="already_committed", gateway_event_id="req:0")))
        self.proxy.log.reset_mock()
        changed = dict(self.finish, usage=dict(self.finish["usage"], credit=99))
        code, reply = self.control.rpc("finish", changed)
        self.assertEqual((code, reply["status"]), (409, "conflict"))
        self.assertTrue(self.proxy.log.called, "conflicting finish replay produced no alert")
        for change in (dict(gateway_event_id="other:0"), dict(sub_seq=1)):
            code, reply = self.control.rpc("finish", dict(self.finish, **change))
            self.assertEqual((code, reply["status"]), (409, "conflict"))
        self.assert_settled_once()

    def test_t020_simultaneous_finish(self):
        self.prepare()
        gate = threading.Barrier(6, timeout=10)

        def submit(_):
            gate.wait()
            code, reply = self.control.rpc("finish", self.finish)
            return code, reply["status"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit, range(6)))
        self.assertCountEqual(results, [(200, "committed")] + [(200, "already_committed")] * 5)
        self.assert_settled_once()

    def test_t021_prepare_reply_lost_before_send(self):
        self.prepare()
        # Go knows only request_id when the prepare reply is lost.
        cancel = dict(epoch="first", request_id="req")
        for _ in range(2):
            self.assertEqual(self.control.rpc("cancel", cancel), (200, dict(ok=True)))
        self.assert_released()
        self.assertFalse(self.control.blocked)
        self.assertEqual(self.db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)
        row, = self.rows()
        self.assertEqual((row["request_id"], row["gateway_event_id"], row["outcome"], row["status"]),
                         ("req", "req:0", "client_aborted", 499))
        self.assertFalse(row.get("credit"))
        self.proxy._after_usage_commit.assert_called_once()
        self.account.consume_credit.assert_not_called()
        self.account.note_success.assert_not_called()

    def test_t021_lost_sender_after_plan_delivery(self):
        self.prepare()
        for _ in range(2):
            self.assertEqual(self.control.rpc("cancel", self.identity), (200, dict(ok=True)))
        self.assert_released()
        self.assert_unknown()
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)

    def test_t021_control_restart_during_stream(self):
        self.prepare()
        self.assertEqual(self.control.rpc("renew", dict(self.identity, seq=1))[0], 200)
        # No graceful close before recovery: leave the old intent on disk.
        replacement = self.start_control("second")
        self.assert_unknown()
        self.assertTrue(replacement.blocked)
        self.assertEqual(replacement.rpc("prepare", dict(self.request, epoch="second"))[1]["decision"],
                         "reject")
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)
        self.assert_unknown()

    def test_t021_interruption_before_commit(self):
        self.prepare()
        with patch.object(self.db, "hybrid_commit", side_effect=sqlite3.OperationalError("fault")):
            with self.assertRaises(sqlite3.OperationalError):
                self.control.rpc("finish", self.finish)
        self.assertEqual(self.db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.assertEqual(self.rows(), [])
        self.start_control("second")
        self.assert_unknown()

    def test_t021_restart_after_commit_before_ack(self):
        self.prepare()
        self.control.rpc("finish", self.finish)
        self.assert_settled_once()
        self.control.close()
        self.db.close()
        self.db = wb_ledger.Ledger(self.root, lambda row: "cn")
        self.addCleanup(self.db.close)
        replacement = self.start_control("second")
        self.assertFalse(replacement.blocked)
        # Probe the durable marker directly. Old-epoch RPCs cannot pass HTTP admission.
        self.assertEqual(replacement.rpc("finish", self.finish)[1]["status"], "already_committed")
        self.assert_settled_once()
        request = dict(self.request, epoch="second")
        self.assertEqual(replacement.rpc("prepare", request)[1]["decision"], "reject")
        # A fresh admission may temporarily acquire another account slot
        # before hybrid_begin encounters the durable duplicate.
        self.assertEqual(self.proxy.account_slot_release.call_count, self.proxy.admitted.call_count)
        self.assertEqual(len(self.rows()), 1)
        self.account.consume_credit.assert_called_once_with(0.125)
        self.assertFalse(replacement.live)

    def test_t021_fault_after_sqlite_commit(self):
        self.prepare()
        self.proxy._after_usage_commit.side_effect = RuntimeError("post-commit fault")
        try:
            self.control.rpc("finish", self.finish)
        except RuntimeError as exc:
            self.assertEqual(str(exc), "post-commit fault")
        self.proxy._after_usage_commit.side_effect = None
        self.assertEqual(self.control.rpc("finish", self.finish)[1]["status"], "already_committed")
        self.assert_released()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.db.hybrid_counts(), dict(pending=0, unresolved=0))
        # A failed metrics hook must not silently skip the balance adjustment.
        self.account.consume_credit.assert_called_once_with(0.125)

    def test_t021_shutdown_with_active_lease(self):
        self.prepare()
        self.control.close()
        self.assertFalse(self.control.worker.is_alive())
        self.assert_released()
        self.assert_unknown()
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)

    def test_t021_unresolved_finish_and_cancel_replay(self):
        self.prepare()
        msg = dict(self.finish, outcome="unresolved", status=503, usage=None)
        self.assertEqual(self.control.rpc("finish", msg)[1]["status"], "unresolved")
        self.assertEqual(self.control.rpc("cancel", self.identity), (200, dict(ok=True)))
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)
        self.assert_released()
        self.assert_unknown()

    def test_renew_identity_sequence_and_expiry(self):
        self.prepare()
        lease = self.control.live["req"]
        renew = dict(self.identity, seq=1)
        with lease.lock:
            lease.deadline = time.monotonic() + 5
            old = lease.deadline
        self.assertEqual(self.control.rpc("renew", renew), (200, dict(ok=True)))
        extended = lease.deadline
        self.assertGreater(extended, old)
        for invalid in (renew, dict(renew, seq=0), dict(renew, seq=2, lease_id="other"),
                        dict(renew, seq=2, attempt_id="other")):
            self.assertEqual(self.control.rpc("renew", invalid)[0], 409)
            self.assertEqual(lease.deadline, extended)
        with lease.lock:
            lease.deadline = time.monotonic() - 1
        self.assertEqual(self.control.rpc("renew", dict(renew, seq=2))[0], 409)
        self.assertEqual(self.control.rpc("finish", self.finish)[0], 409)
        self.assertTrue(self.released.wait(5), "lease reaper did not release slots")
        with lease.lock:  # release() removes live entry after returning the key slot.
            self.assertTrue(lease.closed)
        self.assert_released()
        self.assert_unknown()
        self.assertTrue(self.control.blocked)
        self.assertEqual(self.control.rpc("cancel", self.identity)[0], 200)
        self.assert_released()
