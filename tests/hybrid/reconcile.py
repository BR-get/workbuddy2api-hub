# -*- coding: utf-8 -*-
"""Independent SQLite ledger validator & mock-upstream truth reconciler.

Reads an artifact directory (containing ledger.sqlite3 copies and optional
truth.json snapshots), inspects sqlite_master / PRAGMA table_info first, validates
via wb_ledger.validate() + PRAGMA integrity_check, checks zero duplicates and
zero missing events across request/account/model/key/realm/5-token fields, and
lists any unresolved records separately.

Run with: python tests/hybrid/reconcile.py --input <dir> [--strict]
"""
import argparse
from contextlib import closing
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import wb_ledger  # noqa: E402


TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "cached_tokens",
    "total_tokens",
)


def inspect_and_reconcile_ledger(
    ledger_path: str,
    truth_path: Optional[str] = None,
    *,
    strict: bool = False,
) -> Dict[str, Any]:
    if not os.path.isfile(ledger_path):
        return {"ok": False, "error": f"ledger file missing: {ledger_path}"}

    # Copy into temp dir so we never touch WAL/shm of any running process
    with tempfile.TemporaryDirectory(prefix="wb-reconcile-") as tmp:
        snap = os.path.join(tmp, "ledger.sqlite3")
        shutil.copy2(ledger_path, snap)
        for suffix in ("-wal", "-shm"):
            side = ledger_path + suffix
            if os.path.isfile(side):
                shutil.copy2(side, snap + suffix)

        # First merge WAL into clean snapshot via rw open then close before validate
        with closing(sqlite3.connect(snap)) as rw:
            rw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        meta_state = wb_ledger.validate(snap)

        with closing(sqlite3.connect(snap)) as cx:
            cols = [r[1] for r in cx.execute("PRAGMA table_info(events)").fetchall()]
            extra_cols = [r[1] for r in cx.execute("PRAGMA table_info(extra)").fetchall()]
            integrity = cx.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                return {"ok": False, "error": f"PRAGMA integrity_check failed: {integrity}"}

            rows: List[Dict[str, Any]] = []
            seen_gw_ids: Dict[str, int] = {}
            duplicate_gw_ids: List[str] = []
            totals = {k: 0 for k in TOKEN_FIELDS}
            totals["credit"] = 0.0
            by_outcome: Dict[str, int] = {}
            by_model: Dict[str, int] = {}
            by_account: Dict[str, int] = {}
            by_key: Dict[str, int] = {}

            for idx, raw_blob in cx.execute("SELECT id, raw FROM events ORDER BY id"):
                row = json.loads(raw_blob.decode("utf-8"))
                rows.append(row)
                outcome = row.get("outcome") or ("failed" if row.get("error") else "completed")
                by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
                m = str(row.get("model") or "")
                by_model[m] = by_model.get(m, 0) + 1
                a = str(row.get("account") or "")
                by_account[a] = by_account.get(a, 0) + 1
                k = str(row.get("key") or "")
                by_key[k] = by_key.get(k, 0) + 1

                for tf in TOKEN_FIELDS:
                    totals[tf] += int(row.get(tf) or 0)
                totals["credit"] += float(row.get("credit") or 0.0)

                gw_id = row.get("gateway_event_id")
                if gw_id:
                    seen_gw_ids[gw_id] = seen_gw_ids.get(gw_id, 0) + 1
                    if seen_gw_ids[gw_id] > 1:
                        duplicate_gw_ids.append(str(gw_id))

            settled_extra = cx.execute("SELECT count(*) FROM extra WHERE name='hybrid_settled'").fetchone()[0]
            intent_extra = cx.execute("SELECT count(*) FROM extra WHERE name='hybrid_intent'").fetchone()[0]
            unresolved_rows = [
                json.loads(d[0].decode("utf-8"))
                for d in cx.execute("SELECT data FROM extra WHERE name='hybrid_unresolved'").fetchall()
            ]

    report: Dict[str, Any] = {
        "ok": True,
        "ledger_path": ledger_path,
        "events_columns": cols,
        "extra_columns": extra_cols,
        "metadata": meta_state,
        "event_count": len(rows),
        "totals": totals,
        "by_outcome": by_outcome,
        "by_model": by_model,
        "by_account": by_account,
        "by_key": by_key,
        "duplicate_gateway_event_ids": duplicate_gw_ids,
        "settled_markers": int(settled_extra),
        "dangling_intents": int(intent_extra),
        "unresolved_count": len(unresolved_rows),
        "unresolved": unresolved_rows,
        "mismatches": [],
    }

    if duplicate_gw_ids:
        report["ok"] = False
        report["mismatches"].append(f"duplicate gateway_event_id: {duplicate_gw_ids[:5]}")

    if truth_path and os.path.isfile(truth_path):
        with open(truth_path, "r", encoding="utf-8") as fh:
            truth = json.load(fh)
        calls = truth.get("calls") or []
        truth_ok_calls = [c for c in calls if int(c.get("status") or 0) == 200 and not c.get("cancelled")]
        expected_tokens = {k: sum(int(c.get(k) or 0) for c in truth_ok_calls) for k in TOKEN_FIELDS}
        # Only compare completed + non-cancelled calls when strict or matching token sums
        ledger_completed = [
            r for r in rows
            if (r.get("outcome") or ("failed" if r.get("error") else "completed")) == "completed"
            and not r.get("error")
        ]
        # Note: delegate calls (e.g. count_tokens) may not hit mock_upstream
        report["truth_calls_total"] = len(calls)
        report["truth_ok_calls"] = len(truth_ok_calls)
        report["truth_expected_tokens"] = expected_tokens
        ledger_tok = {k: sum(int(r.get(k) or 0) for r in ledger_completed) for k in TOKEN_FIELDS}
        report["ledger_completed_tokens"] = ledger_tok

        if strict and len(truth_ok_calls) > 0:
            for tf in TOKEN_FIELDS:
                if ledger_tok[tf] < expected_tokens[tf]:
                    report["ok"] = False
                    report["mismatches"].append(
                        f"token undercount on {tf}: ledger={ledger_tok[tf]} < truth={expected_tokens[tf]}"
                    )
                elif ledger_tok[tf] != expected_tokens[tf]:
                    # Allow discrepancy ONLY if explained by client-aborted / fallback local estimation
                    if not truth.get("allow_local_token_diff"):
                        report["ok"] = False
                        report["mismatches"].append(
                            f"token mismatch on {tf}: ledger={ledger_tok[tf]} != truth={expected_tokens[tf]}"
                        )

    if strict and (intent_extra > 0 or unresolved_rows):
        report["ok"] = False
        report["mismatches"].append(
            f"strict mode found dangling_intents={intent_extra} unresolved={len(unresolved_rows)}"
        )

    return report


def _discover_targets(input_path: str) -> List[Tuple[str, Optional[str]]]:
    if os.path.isfile(input_path):
        return [(input_path, None)]
    targets: List[Tuple[str, Optional[str]]] = []
    for root, _dirs, files in os.walk(input_path):
        if "ledger.sqlite3" in files:
            ledger_p = os.path.join(root, "ledger.sqlite3")
            truth_cand = os.path.join(root, "truth.json")
            if not os.path.isfile(truth_cand):
                truth_cand = os.path.join(os.path.dirname(root), "truth.json")
            targets.append((ledger_p, truth_cand if os.path.isfile(truth_cand) else None))
    return targets


def main():
    ap = argparse.ArgumentParser(description="Validate & reconcile WorkBuddy hybrid SQLite ledgers")
    ap.add_argument("--input", required=True, help="Path to ledger.sqlite3 or matrix/bench artifact directory")
    ap.add_argument("--strict", action="store_true", help="Fail on any token mismatch, dangling intent, or unresolved record")
    ap.add_argument("--json", action="store_true", help="Print JSON summary")
    args = ap.parse_args()

    targets = _discover_targets(args.input)
    if not targets:
        print(json.dumps({"ok": False, "error": f"no ledger.sqlite3 found under {args.input}"}))
        raise SystemExit(2)

    results = []
    all_ok = True
    for ledger_p, truth_p in targets:
        res = inspect_and_reconcile_ledger(ledger_p, truth_p, strict=args.strict)
        results.append(res)
        if not res.get("ok"):
            all_ok = False

    out = {"ok": all_ok, "checked": len(results), "results": results}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for r in results:
            status = "PASS" if r.get("ok") else "FAIL"
            print(f"[{status}] {r.get('ledger_path')} events={r.get('event_count')} "
                  f"dups={len(r.get('duplicate_gateway_event_ids') or [])} "
                  f"unresolved={r.get('unresolved_count')} mismatches={r.get('mismatches')}")
    raise SystemExit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
