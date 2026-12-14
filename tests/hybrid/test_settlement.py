"""Settlement invariants on disposable primary ledgers, without a gateway or network."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import wb_data_backup as backup
import wb_ledger

ROW = dict(at=1700000000, realm="cn", model="mock", account="mock-account", key="mock-id",
           outcome="completed", prompt_tokens=5, completion_tokens=2, reasoning_tokens=1,
           cached_tokens=3, total_tokens=7, credit=0.0123456789)


class SettlementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wb-settlement-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.directories("source")
        wb_ledger.convert(self.source["usage"])
        self.db = wb_ledger.Ledger(self.source["usage"], lambda row: "cn")
        self.addCleanup(self.db.close)

    def directories(self, name):
        paths = {group: self.root / name / group for group in backup.GROUPS}
        for path in paths.values():
            path.mkdir(parents=True)
        return paths

    def verify(self, db, n):
        with db.connect() as cx:
            state = wb_ledger._verify(cx)
            self.assertEqual((state["requests"], state["tokens"]), (n, n * 7))
            self.assertAlmostEqual(state["credit"], n * ROW["credit"], places=12)
            self.assertEqual(cx.execute("SELECT n,prompt_tokens,completion_tokens,reasoning_tokens,"
                                        "cached_tokens,total_tokens FROM account_totals").fetchall(),
                             [(n, 5*n, 2*n, n, 3*n, 7*n)] if n else [])

    def test_replay_conflict_and_identity(self):
        db = self.db
        self.assertIsNone(db.hybrid_check("req", "a"))
        self.assertEqual(db.hybrid_commit("req", "e", "a", ROW), "conflict")
        self.assertTrue(db.hybrid_begin("req", "e"))
        self.assertFalse(db.hybrid_begin("req", "e"))
        db.hybrid_unresolved("req", "wrong")
        self.assertEqual(db.hybrid_commit("req", "wrong", "a", ROW), "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        row = dict(ROW, request_id="spoof", gateway_event_id="spoof:2", note="fixture-only")
        self.assertEqual(db.hybrid_commit("req", "e", "a", row), "committed")
        self.assertEqual(row["request_id"], "spoof")
        db.hybrid_unresolved("req", "e")
        self.assertFalse(db.hybrid_begin("req", "next"))
        for digest, result in [("a", "already_committed"), ("b", "conflict")]:
            self.assertEqual(db.hybrid_check("req", digest), result)
            self.assertEqual(db.hybrid_commit("req", "e", digest, ROW), result)
        with db.open("rb", None) as stream:
            raw = stream.read()
            self.assertEqual(json.loads(raw), dict(row, request_id="req", gateway_event_id="req:0"))
            self.assertEqual(len(raw), db.key()[0])
            self.assertTrue(raw.endswith(b"\n"))
        with db.connect() as cx:
            data, = cx.execute("SELECT data FROM extra WHERE name='hybrid_settled'").fetchone()
            self.assertEqual(set(json.loads(data)), {"request_id", "epoch", "ts_ms", "digest"})
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.verify(db, 1)

    def test_reuse_is_exclusive_and_preserves_transaction_settings(self):
        db = self.db
        db.hybrid_recover("e")
        self.assertIsNone(db._hybrid_writer)
        with patch.object(db, "connection", wraps=db.connection) as opened:
            db.hybrid_begin("one", "e")
            writer = db._hybrid_writer
            statements = []
            writer.set_trace_callback(statements.append)
            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(db.hybrid_commit, "one", "e", "d", ROW)
                self.assertEqual(result.result(timeout=10), "committed")
                pool.submit(db.hybrid_begin, "two", "e").result(timeout=10)
                pool.submit(db.hybrid_unresolved, "two", "e").result(timeout=10)
            writer.set_trace_callback(None)
            self.assertEqual(statements.count("BEGIN IMMEDIATE"), 3)
            self.assertEqual(statements.count("COMMIT"), 3)
            opened.assert_called_once_with(check_same_thread=False)
            self.assertFalse(writer.in_transaction)
            with db.connect() as reader:
                for pragma in ("synchronous", "journal_mode", "trusted_schema", "busy_timeout"):
                    sql = "PRAGMA " + pragma
                    self.assertEqual(writer.execute(sql).fetchone(), reader.execute(sql).fetchone())
            db.hybrid_check("one", "d")
            db.hybrid_counts()
            db.append((json.dumps(ROW) + "\n").encode())
            self.assertEqual(opened.call_count, 5)
        self.verify(db, 2)

    def test_close_waits_for_commit_and_fences_late_calls(self):
        db = self.db
        db.hybrid_begin("r", "old")
        writer = db._hybrid_writer
        started, release, closing = threading.Event(), threading.Event(), threading.Event()
        save = wb_ledger._save

        def pause(cx, state):
            save(cx, state)
            started.set()
            self.assertTrue(release.wait(10))

        def shutdown():
            closing.set()
            db.hybrid_close()

        with patch.object(wb_ledger, "_save", pause), ThreadPoolExecutor(2) as pool:
            commit = pool.submit(db.hybrid_commit, "r", "old", "d", ROW)
            try:
                self.assertTrue(started.wait(5))
                stop = pool.submit(shutdown)
                self.assertTrue(closing.wait(5))
                self.assertFalse(stop.done())
                self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
            finally:
                release.set()
            self.assertEqual(commit.result(timeout=5), "committed")
            stop.result(timeout=5)
        db.hybrid_close()
        with self.assertRaises(sqlite3.ProgrammingError):
            writer.execute("SELECT 1")
        with self.assertRaises(sqlite3.OperationalError):
            db.hybrid_begin("late", "old")
        db.hybrid_recover("new")
        self.assertTrue(db.hybrid_begin("next", "new"))
        self.verify(db, 1)

    def test_replacement_requires_recovery_and_mid_transaction_swap_rolls_back(self):
        db = self.db
        db.hybrid_recover("old")
        db.hybrid_begin("r", "old")
        # Windows forbids replacing a file with live SQLite handles. Simulate
        # the identity change at the pre-commit check, then swap real files.
        with patch.object(db, "_file_identity", side_effect=[db._hybrid_identity, (0, -1)]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "replaced"):
                db.hybrid_commit("r", "old", "d", ROW)
        self.assertIsNone(db._hybrid_writer)
        self.verify(db, 0)
        other = self.directories("swap")["usage"]
        wb_ledger.convert(other)
        replacement = wb_ledger.Ledger(other, None)
        replacement.hybrid_begin("pending", "old")
        replacement.close()
        os.replace(other / wb_ledger.NAME, db.file)
        with self.assertRaisesRegex(sqlite3.OperationalError, "replaced"):
            db.hybrid_begin("late", "old")
        db.hybrid_recover("new")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.assertEqual(db.hybrid_commit("pending", "old", "d", ROW), "conflict")
        self.assertTrue(db.hybrid_begin("new", "new"))
        self.assertEqual(db.hybrid_commit("new", "new", "d", ROW), "committed")
        self.verify(db, 1)

    def test_concurrent_writers(self):
        db = self.db
        db.keep_open()
        barrier = threading.Barrier(12, timeout=15)

        def submit(i):
            barrier.wait()
            created = db.hybrid_begin("shared", "e")
            barrier.wait()
            digest = str(i % 2)
            result = db.hybrid_commit("shared", "e", digest, ROW)
            rid = "unique-" + str(i)
            self.assertTrue(db.hybrid_begin(rid, "e"))
            self.assertEqual(db.hybrid_commit(rid, "e", digest, ROW), "committed")
            return created, digest, result

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(submit, range(12)))
        self.assertEqual(sum(created for created, _, _ in results), 1)
        winner, = [d for _, d, result in results if result == "committed"]
        for _, digest, result in results:
            if result != "committed":
                self.assertEqual(result, "already_committed" if digest == winner else "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.verify(db, 13)

    def test_rollback_after_append_and_locked_writer(self):
        db = self.db
        db.hybrid_begin("r", "e")
        with db.connect(True) as cx:
            cx.execute("""CREATE TRIGGER fail_marker BEFORE UPDATE ON extra
                          WHEN NEW.name='hybrid_settled' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fault"):
            db.hybrid_commit("r", "e", "d", ROW)
        self.verify(db, 0)
        with db.connect(True) as cx:
            cx.execute("DROP TRIGGER fail_marker")
            self.assertIsNone(db._hybrid_writer)
            connect = db.connection

            def impatient(**kwargs):
                other = connect(**kwargs)
                other.execute("PRAGMA busy_timeout=10")
                return other

            with patch.object(db, "connection", impatient), self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                db.hybrid_commit("r", "e", "d", ROW)
        self.assertIsNone(db.hybrid_check("r", "d"))
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.assertEqual(db.hybrid_commit("r", "e", "d", ROW), "committed")
        self.verify(db, 1)

    def test_full_database_rolls_back(self):
        db = self.db
        self.assertTrue(db.hybrid_begin("full", "e"))
        cx = db._hybrid_writer
        pages = cx.execute("PRAGMA page_count").fetchone()[0]
        cx.execute(f"PRAGMA max_page_count={pages}")
        with self.assertRaisesRegex(sqlite3.OperationalError, "full"):
            db.hybrid_commit("full", "e", "d", dict(ROW, note="x" * 262144))
        self.verify(db, 0)
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        db.hybrid_unresolved("full", "e")
        self.assertEqual(db.hybrid_commit("full", "e", "d", ROW), "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))

    def test_collision_never_overwrites_another_request(self):
        db = self.db
        with patch.object(wb_ledger.hashlib, "sha256") as hashed:
            hashed.return_value.digest.return_value = bytes(32)
            self.assertTrue(db.hybrid_begin("first", "e"))
            with self.assertRaises(sqlite3.IntegrityError):
                db.hybrid_begin("other", "e")
            self.assertEqual(db.hybrid_commit("first", "e", "d", ROW), "committed")
            with self.assertRaises(sqlite3.IntegrityError):
                db.hybrid_check("other", "d")
        self.verify(db, 1)

    def test_process_loss_before_commit_and_after_commit_before_ack(self):
        program = """
import os, sys, json, wb_ledger
db = wb_ledger.Ledger(sys.argv[1], None)
db.keep_open()
assert db.hybrid_begin('ack', 'old')
assert db.hybrid_commit('ack', 'old', 'd', json.loads(sys.argv[2])) == 'committed'
assert db.hybrid_begin('lost', 'old')
save = wb_ledger._save
def crash(cx, state):
    save(cx, state)
    os._exit(42)
wb_ledger._save = crash
db.hybrid_commit('lost', 'old', 'd', json.loads(sys.argv[2]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, self.db.directory, json.dumps(ROW)],
                                cwd=ROOT, timeout=20)
        self.assertEqual(result.returncode, 42)
        db = wb_ledger.Ledger(self.db.directory, None)
        self.addCleanup(db.close)
        self.assertTrue(db.hybrid_begin("current", "new"))
        for _ in range(2):
            db.hybrid_recover("new")
            self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=1))
        self.assertFalse(db.hybrid_begin("late", "old"))
        self.assertFalse(db.hybrid_begin("lost", "new"))
        self.assertEqual(db.hybrid_commit("lost", "old", "d", ROW), "conflict")
        self.assertEqual(db.hybrid_commit("ack", "old", "d", ROW), "already_committed")
        self.verify(db, 1)

    def test_prune_and_wal_backup_restore(self):
        db = self.db
        db.keep_open()
        db.hybrid_recover("e")
        for rid in ("first", "second", "unknown", "pending"):
            self.assertTrue(db.hybrid_begin(rid, "e"))
        for rid in ("first", "second"):
            self.assertEqual(db.hybrid_commit(rid, "e", "d", ROW), "committed")
        for _ in range(2):
            db.hybrid_unresolved("unknown", "e")
        db.append((json.dumps(ROW) + "\n").encode())
        with patch.dict(os.environ, ACCOUNTS_DIR=str(self.source["accounts"]),
                        WB_PROXY_USAGE_DIR=db.directory, WB_PROXY_CATALOG_DIR=str(self.root / "catalog")):
            import wb_proxy
            with patch.object(wb_proxy, "_row_cost", return_value={"known": False}):
                result = db.prune(0, 1, None, wb_proxy._PrunedUsageAggregator())
        self.assertEqual(result["pruned_rows"], 2)
        self.assertEqual([r["_agg_count"] for r in db.archived()], [2])
        self.assertEqual(db.hybrid_commit("first", "e", "d", ROW), "already_committed")
        archive = io.BytesIO()
        backup.write_zip(self.source, archive)
        target = self.directories("restored")
        archive.seek(0)
        staged = backup.stage(target, archive, len(archive.getvalue()))
        backup.choose(target, staged["id"], True)
        self.assertEqual(backup.apply_pending(target), "restored")
        wb_ledger.validate(target["usage"] / wb_ledger.NAME)
        restored = wb_ledger.Ledger(target["usage"], None)
        self.addCleanup(restored.close)
        self.assertEqual(restored.hybrid_counts(), dict(pending=1, unresolved=1))
        restored.hybrid_recover("next")
        self.assertEqual(restored.hybrid_counts(), dict(pending=0, unresolved=2))
        self.assertEqual(restored.hybrid_commit("pending", "e", "d", ROW), "conflict")
        self.assertEqual(restored.hybrid_commit("first", "next", "d", ROW), "already_committed")
        self.assertEqual(restored.hybrid_check("second", "different"), "conflict")
        self.verify(restored, 3)


if __name__ == "__main__":
    unittest.main()
