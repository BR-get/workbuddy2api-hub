# -*- coding: utf-8 -*-
"""Tests for Schlen route table and masked account snapshot."""

import json
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_schlen_routes as routes  # noqa: E402
import wb_schlen_snapshot as snapshot  # noqa: E402


class RouteTableTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "schemaVersion": 1,
            "routeSecret": "s3cr3t",
            "requireSignature": True,
            "routes": {
                "default": {"promptHookProfile": "default", "realm": "cn", "allowedModels": ["deepseek-v4.1-flash"]},
                "inst-a": {"promptHookProfile": "profile-a", "realm": "cn", "allowedModels": ["deepseek-v4.1-flash"],
                           "allowUserPromptHook": False},
                "inst-b": {"promptHookProfile": "profile-b", "realm": "intl", "allowUserPromptHook": True},
            },
        }
        self.table = routes.RouteTable(self.data)

    def test_signed_instance_resolves(self):
        sig = routes.sign_instance("inst-a", "s3cr3t")
        decision = self.table.resolve({routes.HEADER_INSTANCE: "inst-a", routes.HEADER_SIG: sig})
        self.assertTrue(decision.trusted)
        self.assertEqual(decision.profile, "profile-a")
        self.assertEqual(decision.realm, "cn")
        self.assertTrue(decision.model_allowed("deepseek-v4.1-flash"))
        self.assertFalse(decision.model_allowed("other-model"))

    def test_spoofed_signature_falls_back_to_default(self):
        decision = self.table.resolve({routes.HEADER_INSTANCE: "inst-a", routes.HEADER_SIG: "bad"})
        self.assertFalse(decision.trusted)
        self.assertEqual(decision.profile, "default")
        self.assertEqual(decision.reason, "invalid_route_signature")

    def test_missing_or_unknown_instance_restricted_default(self):
        self.assertFalse(self.table.resolve({}).trusted)
        sig = routes.sign_instance("unknown", "s3cr3t")
        decision = self.table.resolve({routes.HEADER_INSTANCE: "unknown", routes.HEADER_SIG: sig})
        self.assertFalse(decision.trusted)
        self.assertEqual(decision.reason, "unknown_instance")
        self.assertEqual(decision.profile, "default")

    def test_user_prompt_hook_requires_explicit_route_option(self):
        a = self.table.resolve({routes.HEADER_INSTANCE: "inst-a", routes.HEADER_SIG: routes.sign_instance("inst-a", "s3cr3t")})
        b = self.table.resolve({routes.HEADER_INSTANCE: "inst-b", routes.HEADER_SIG: routes.sign_instance("inst-b", "s3cr3t")})
        self.assertFalse(a.allow_user_prompt_hook)
        self.assertTrue(b.allow_user_prompt_hook)


class SnapshotTests(unittest.TestCase):
    def test_masked_snapshot_contains_no_raw_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = os.path.join(tmp, "accounts")
            os.makedirs(accounts)
            account = {
                "uid": "u-1", "nickname": "masked", "realm": "cn", "enabled": True,
                "accessToken": "RAW_ACCESS_SECRET", "refreshToken": "RAW_REFRESH_SECRET",
                "machineId": "RAW_MACHINE_ID", "sessionId": "RAW_SESSION_ID",
                "tokenExpired": False, "accessTokenLeftSeconds": 100,
            }
            settings = {"panel_password_hash": "RAW_PASSWORD_HASH", "promptFresh": True}
            with open(os.path.join(accounts, "u-1.json"), "w", encoding="utf-8") as fh:
                json.dump(account, fh)
            with open(os.path.join(accounts, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump(settings, fh)
            out = os.path.join(tmp, "snapshot.zip")
            result = snapshot.write_masked_snapshot(accounts, out)
            self.assertFalse(result["metadata"]["secretsIncluded"])
            self.assertEqual(result["metadata"]["mode"], "masked")
            with zipfile.ZipFile(out) as zf:
                content = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist())
            self.assertNotIn("RAW_ACCESS_SECRET", content)
            self.assertNotIn("RAW_REFRESH_SECRET", content)
            self.assertNotIn("RAW_MACHINE_ID", content)
            self.assertNotIn("RAW_SESSION_ID", content)
            self.assertNotIn("RAW_PASSWORD_HASH", content)
            self.assertIn('"realm": "cn"', content)
            self.assertIn('"tokenExpired": false', content)
            self.assertIn('"accessTokenLeftSeconds": 100', content)


if __name__ == "__main__":
    unittest.main()
