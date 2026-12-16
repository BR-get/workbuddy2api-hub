import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
import wb_credit_sync


class TestCreditAutoSync(unittest.TestCase):
    def test_allocate_delta_exact_sum(self):
        allocs = wb_credit_sync.allocate_delta(1.00, [(1, 100.0), (2, 100.0), (3, 100.0)])
        self.assertEqual(len(allocs), 3)
        self.assertAlmostEqual(sum(v for _, v in allocs), 1.00, places=2)
        # Higher weight gets proportional share
        allocs2 = wb_credit_sync.allocate_delta(2.50, [(10, 1000.0), (11, 4000.0)])
        self.assertEqual(allocs2, [(10, 0.5), (11, 2.0)])

    def test_backfill_codearts_and_raccoon_delta(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "ledger.sqlite3")
            con = sqlite3.connect(db)
            con.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY, at NUMERIC, realm TEXT, account TEXT, "
                "model TEXT, key TEXT, outcome TEXT, n INTEGER, prompt_tokens INTEGER, "
                "completion_tokens INTEGER, reasoning_tokens INTEGER, cached_tokens INTEGER, "
                "total_tokens INTEGER, credit REAL, raw BLOB)"
            )
            for eid, realm, acct, pt, ct in [
                (1, "codearts", "ca-1", 10000, 500),
                (2, "codearts", "ca-1", 30000, 1500),
                (3, "raccoon", "rc-1", 20000, 1000),
            ]:
                raw = json.dumps({"model": "m", "realm": realm, "credit": 0}).encode("utf-8")
                con.execute(
                    "INSERT INTO events VALUES (?, 1700000000, ?, ?, 'm', 'k', 'completed', 1, ?, ?, 0, 0, ?, 0.0, ?)",
                    (eid, realm, acct, pt, ct, pt + ct, raw),
                )
            con.commit()
            con.close()

            app = types.SimpleNamespace(USAGE_DIR=td, ACCOUNTS_DIR=td, log=lambda *a, **kw: None)
            syncer = wb_credit_sync.CreditAutoSync(app)
            syncer._baseline[("codearts", "ca-1")] = 100.0
            syncer._baseline[("raccoon", "rc-1")] = 500.0
            syncer._poll_events(1000.0)

            # Mock upstream balance fetch: codearts used 100 -> 101.20 (+1.20), raccoon remain 500 -> 496.50 (-3.50)
            def fake_refresh(realm, uid):
                if realm == "codearts":
                    return True, 101.20
                if realm == "raccoon":
                    return True, 496.50
                return False, None

            syncer._refresh_account = fake_refresh
            syncer._process_key(("codearts", "ca-1"), 1100.0)
            syncer._process_key(("raccoon", "rc-1"), 1100.0)

            con = sqlite3.connect(db)
            rows = con.execute("SELECT id, credit, CAST(raw AS TEXT) FROM events ORDER BY id").fetchall()
            con.close()

            self.assertAlmostEqual(rows[0][1] + rows[1][1], 1.20, places=2)
            self.assertAlmostEqual(rows[2][1], 3.50, places=2)
            self.assertEqual(json.loads(rows[0][2]).get("credit_source"), "delta_backfill")
            self.assertEqual(json.loads(rows[2][2]).get("credit_source"), "delta_backfill")

            # Negative delta (e.g. top-up / check-in) must not write negative credit
            syncer._pending[("raccoon", "rc-1")] = {"first": 1200.0, "last": 1200.0, "items": [(99, 100.0)]}
            syncer._refresh_account = lambda r, u: (True, 600.0)
            syncer._process_key(("raccoon", "rc-1"), 1300.0)
            self.assertEqual(syncer._baseline[("raccoon", "rc-1")], 600.0)


if __name__ == "__main__":
    unittest.main()
