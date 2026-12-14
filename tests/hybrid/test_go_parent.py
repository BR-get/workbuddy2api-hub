"""Go owns the listener and ledger across Python worker restarts."""
import json
import time
import unittest

if __package__:
    from . import test_autonomous as auto
    from .test_compatibility import request
else:
    import test_autonomous as auto
    from test_compatibility import request


class GoParent(unittest.TestCase):
    host = auto.HOST
    setUp = auto.Autonomous.setUp
    gateway = auto.Autonomous.gateway
    exchange = auto.Autonomous.exchange
    rows = auto.Autonomous.rows
    health = auto.Autonomous.health
    chat = auto.Autonomous.chat
    settled = auto.Autonomous.settled

    def wait_panel(self, expected):
        until = time.monotonic() + 25
        while time.monotonic() < until:
            if json.loads(self.exchange()[2])["panel"] is expected:
                return
            time.sleep(.04)
        self.fail(f"panel did not reach {expected}")

    def login(self):
        code, payload = request(self, "/panel/login", {"password": "admin"})
        self.assertEqual(code, 200, payload)
        return {"Origin": f"http://{self.host}:{self.port}", "X-Panel-Token": payload["token"]}

    def test_restart(self):
        with self.gateway(panel=True) as proc:
            self.wait_panel(True)
            base = "/settings/gateway"
            for action in ("/reload", "/restart-panel"):
                self.assertEqual(request(self, base + action, {})[0], 401)
            self.assertEqual(request(self, "/accounts/credits/grants", headers=auto.AUTH)[0], 401)
            auth = self.login()
            code, reply = request(self, base, headers=auth)
            self.assertEqual(code, 200)
            status = reply["runtime"]
            self.assertTrue(status["managed_panel"] and status["panel_healthy"])
            self.assertNotEqual(proc.pid, status["panel_pid"])
            self.assertEqual(request(self, "/v1/models", headers=auth)[0], 200)
            self.assertEqual(request(self, "/v1/chat/completions", auto.CHAT, auth)[0], 401)
            self.assertEqual(request(self, "/accounts/credits/grants", headers=auth)[0], 200)
            self.assertEqual(request(self, "/v1/media/tasks", headers={**auth, **auto.AUTH})[0], 200)
            self.assertEqual(request(self, "/v1/models", headers={**auto.AUTH, "X-Panel-Token":"invalid"})[0], 401)
            self.chat()
            for action in ("/reload", "/restart-panel"):
                code, reply = request(self, base + action, {}, auth)
                self.assertEqual(code, 200, reply)
            self.wait_panel(False)
            self.chat(stream=True)
            self.wait_panel(True)
            auth = self.login()
            current = request(self, base, headers=auth)[1]["runtime"]
            self.assertGreater(current["panel_restarts"], status["panel_restarts"])
            self.assertNotEqual(current["panel_pid"], status["panel_pid"])
            self.assertEqual(len(self.rows()), 2)
            self.assertEqual(request(self, "/shutdown", {}, auth)[0], 200)
            self.assertEqual(proc.wait(timeout=20), 0)
