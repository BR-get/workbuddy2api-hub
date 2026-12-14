"""T015-T017 and T024 through the built Go gateway and real Python admission."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

if __package__:
    from . import mock_upstream
    from .test_compatibility import CHAT, KEY, request, sandbox
else:
    import mock_upstream
    from test_compatibility import CHAT, KEY, request, sandbox

NATIVE = "/v1/chat/completions"
COMPAT = "/v1/messages"
UID = "mock-cn-acct-1"
BEIJING = timezone(timedelta(hours=8))

# Only observe the real global semaphore's blocking wait. Do not replace
# acquire/release or any admission decision. Runs in the disposable child.
_WAIT_OBSERVER = """
import threading
from pathlib import Path
_wait = threading.Condition.wait
def observed_wait(self, timeout=None):
    slots = getattr(sys.modules['__main__'], '_chat_slots', None)
    if self is getattr(slots, '_cond', None):
        Path(__file__).with_name('waiting').touch()
    return _wait(self, timeout)
threading.Condition.wait = observed_wait
"""

# Advance the statistics clock only in the isolated supervisor. IPC, deadlines,
# panel sessions and the live 60-second ring retain their actual clocks.
_CLOCK = """
import time
from pathlib import Path
_real_time = time.time
_clock = Path(__file__).with_name('clock')
def policy_time():
    caller = sys._getframe(1)
    if caller.f_code.co_filename.endswith(('wb_proxy.py', 'wb_time.py')) and caller.f_code.co_name in (
            'record_usage', 'record_error', 'daily_usage_stats', 'localtime', 'day_key'):
        return float(_clock.read_text())
    return _real_time()
time.time = policy_time
"""


def key_entry(name="main", **options):
    return dict(id=name, name=name, key=KEY if name == "main" else KEY + "-" + name,
                realm="cn", **options)


def call(gw, path, secret=KEY):
    return request(gw, path, dict(CHAT, max_tokens=32), {"Authorization": "Bearer " + secret})


def panel(gw, path, body=None):
    headers = {"X-Panel-Token": gw._panel_login(), "Origin": gw.base_url}
    status, value = request(gw, path, body, headers)
    if status != 200:
        raise AssertionError((path, status, value))
    return value


def set_clock(root, stamp):
    tmp = root / "next"
    tmp.write_text(str(stamp.timestamp()), encoding="ascii")
    tmp.replace(root / "clock")


@contextmanager
def gateway(keys, *, limit=8, account_limit=0, wait=0.25, observer="", stamp=None):
    options = dict(api_keys=keys, account_max_concurrent=account_limit, stats_tz_beijing=True)
    env = dict(WB_MAX_CONCURRENT_CHAT=str(limit), WB_CHAT_SLOT_WAIT=str(wait))
    with sandbox("go", native=["chat"], settings=options, overrides=env) as (gw, up):
        root = Path(gw.acc_dir).parent
        if stamp:
            set_clock(root, stamp)
        with (root / "sitecustomize.py").open("a", encoding="utf8") as f:
            f.write(observer)
        with gw:
            yield gw, up, gw.hybrid_status()


@contextmanager
def held_request(gw, up, route):
    """Park exactly the first mock response; a second dispatch is observable immediately."""
    arrived, release = threading.Event(), threading.Event()
    starts = []
    dispatch = up._dispatch_chat

    async def hold(*args):
        starts.append(args[-1].account)
        if len(starts) == 1:
            arrived.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        await dispatch(*args)

    with patch.object(up, "_dispatch_chat", hold), ThreadPoolExecutor(2) as pool:
        first = pool.submit(call, gw, route)
        try:
            if not arrived.wait(4):
                raise AssertionError(first.result() if first.done() else "holder never reached mock")
            yield pool, starts, release
        finally:
            release.set()
        status, reply = first.result(timeout=6)
        if status != 200:
            raise AssertionError((status, reply))


class NativePolicy(unittest.TestCase):
    def hits(self, gw, before, native, rejected, compat):
        after = gw.hybrid_status()
        self.assertEqual(before["generation"], after["generation"])
        for bucket, route, expected in (("native", "chat", native), ("rejected", "chat", rejected),
                                        ("delegate", "messages", compat), ("delegate", "chat", 0)):
            def count(snapshot):
                return snapshot["hits"].get(bucket, {}).get(route, 0)
            self.assertEqual(count(after) - count(before), expected, (bucket, route, after))

    def test_T015_authorization(self):
        keys = [key_entry(accounts=[UID]), key_entry("off", enabled=False),
                key_entry("model", models=["only-this-model"]),
                key_entry("scope", accounts=["mock-missing"])]
        with gateway(keys) as (gw, up, before):
            for name, expected in (("wrong", 401), ("off", 401), ("model", 400), ("scope", 503)):
                for route in (NATIVE, COMPAT):
                    with self.subTest(name=name, route=route):
                        status, body = call(gw, route, KEY + "-" + name)
                        self.assertEqual(status, expected, body)
                        self.assertIn("error", body)
                        if name == "model":
                            self.assertIn("only-this-model", body["error"]["message"])
            self.assertEqual(up.state.snapshot()["total_calls"], 0)
            self.assertEqual(call(gw, NATIVE)[0], 200)
            self.assertEqual([c["account"] for c in up.state.snapshot()["calls"]], [UID])
            self.hits(gw, before, 1, 4, 4)

    def test_T016_recheck_after_queue(self):
        for change in ("key", "account"):
            keys = [key_entry(accounts=[UID]), key_entry("reserve")]
            with self.subTest(change=change), gateway(
                    keys, limit=1, wait=7, observer=_WAIT_OBSERVER) as (gw, up, before):
                with held_request(gw, up, COMPAT) as (pool, starts, release):
                    queued = pool.submit(call, gw, NATIVE)
                    marker = Path(gw.acc_dir).parent / "waiting"
                    deadline = time.monotonic() + 3
                    while not marker.exists() and time.monotonic() < deadline and not queued.done():
                        time.sleep(0.01)
                    self.assertTrue(marker.exists(), "native request did not queue")
                    if change == "key":
                        keys[0]["enabled"] = False
                        panel(gw, "/settings/save", {"api_keys": keys})
                    else:
                        panel(gw, "/accounts/set", {"uid": UID, "enabled": False})
                    self.assertFalse(queued.done())
                    release.set()
                    status, body = queued.result(timeout=5)
                    self.assertEqual(starts, [UID], "queued request reached upstream after revocation")
                    self.assertEqual(status, 403 if change == "key" else 503, body)
                self.assertEqual(call(gw, NATIVE)[0], 401 if change == "key" else 503)
                self.assertEqual(up.state.snapshot()["total_calls"], 1)
                self.hits(gw, before, 0, 2, 1)

    def test_T017_shared_limits(self):
        for kind, message in (("global", "concurrent chat limit"), ("key", "concurrency limit"),
                              ("account", "account_max_concurrent")):
            keys = [key_entry(accounts=[UID], concurrency_limit=int(kind == "key"))]
            with self.subTest(limit=kind), gateway(
                    keys, limit=1 if kind == "global" else 8,
                    account_limit=int(kind == "account")) as (gw, up, before):
                for holder, other in ((NATIVE, COMPAT), (COMPAT, NATIVE)):
                    with held_request(gw, up, holder) as (_, starts, _):
                        self.assertEqual(panel(gw, "/usage/live")["active_chats"], 1)
                        status, body = call(gw, other)
                        self.assertEqual(starts, [UID])
                        with self.subTest(contender=other):
                            self.assertEqual(status, 429, body)
                            self.assertEqual(body["error"]["type"], "rate_limit_error")
                            self.assertIn(message, body["error"]["message"])
                    self.assertEqual(call(gw, other)[0], 200, "slot was not released")
                self.assertEqual(up.state.snapshot()["total_calls"], 4)
                self.assertEqual(panel(gw, "/usage/live")["active_chats"], 0)
                self.hits(gw, before, 2, 1, 3)

    def test_T024_daily_quota_and_live_usage(self):
        midnight = datetime(2026, 3, 1, tzinfo=BEIJING)
        usage = dict(prompt_tokens=499990, completion_tokens=10, total_tokens=500000,
                     credit=0.01, prompt_tokens_details={"cached_tokens": 8},
                     completion_tokens_details={"reasoning_tokens": 2})
        keys = [key_entry(accounts=[UID], daily_token_limit=1)]
        stamps = [midnight - timedelta(seconds=1), midnight, midnight + timedelta(days=1)]
        with patch.object(mock_upstream, "_deterministic_usage", return_value=usage), gateway(
                keys, observer=_CLOCK, stamp=stamps[0]) as (gw, up, before):
            expected_rows = []
            for index, stamp in enumerate(stamps):
                set_clock(Path(gw.acc_dir).parent, stamp)
                order = (COMPAT, NATIVE) if index % 2 else (NATIVE, COMPAT)
                for route in order:
                    status, body = call(gw, route)
                    self.assertEqual(status, 200, body)
                    expected_rows.append((int(stamp.timestamp()), route == NATIVE, 500000))
                for route in order:
                    status, body = call(gw, route)
                    self.assertEqual(status, 403, body)
                    self.assertIn("Daily token quota", body["error"]["message"])
                count = len(expected_rows)
                live = panel(gw, "/usage/live")
                self.assertEqual((live["rpm"], live["tpm"], live["active_chats"]),
                                 (count, count * 500000, 0))
                self.assertEqual(up.state.snapshot()["total_calls"], count)
                db = Path(gw.usage_dir) / "ledger.sqlite3"
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as cx:
                    rows = [json.loads(raw) for raw, in cx.execute(
                        "SELECT raw FROM events WHERE outcome='completed' ORDER BY id")]
                    self.assertEqual([(int(r["at"]), bool(r.get("gateway_event_id")), r["total_tokens"])
                                      for r in rows], expected_rows)
                    self.assertEqual({(r["key"], r["account"]) for r in rows}, {("main", UID)})
                    self.assertEqual(cx.execute("SELECT n,total_tokens FROM account_totals").fetchall(),
                                     [(count, count * 500000)])
            self.hits(gw, before, 3, 3, 6)
            for window, tokens in (("today", 1000000), ("month", 2000000), ("all", 3000000)):
                summary = panel(gw, "/usage?realm=cn&range=" + window)
                self.assertEqual(summary["total_tokens"], tokens, window)


if __name__ == "__main__":
    unittest.main()
