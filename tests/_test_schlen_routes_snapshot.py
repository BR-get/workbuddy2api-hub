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

    def test_chacha20_poly1305_rfc8439_vector(self):
        key = bytes(range(0x80, 0xA0))
        nonce = bytes.fromhex("070000004041424344454647")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        plaintext = (
            "Ladies and Gentlemen of the class of '99: If I could offer you "
            "only one tip for the future, sunscreen would be it."
        ).encode("utf-8")
        expected_ct = bytes.fromhex(
            "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6"
            "3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36"
            "92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc"
            "3ff4def08e4b7a9de576d26586cec64b6116"
        )
        expected_tag = bytes.fromhex("1ae10b594f09e26a7e902ecbd0600691")
        ciphertext, tag = snapshot.aead_encrypt(key, nonce, plaintext, aad=aad)
        self.assertEqual(ciphertext, expected_ct)
        self.assertEqual(tag, expected_tag)
        self.assertEqual(snapshot.aead_decrypt(key, nonce, ciphertext, tag, aad=aad), plaintext)

    def test_encrypted_snapshot_roundtrip_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = os.path.join(tmp, "accounts")
            os.makedirs(accounts)
            with open(os.path.join(accounts, "u-1.json"), "w", encoding="utf-8") as fh:
                json.dump({"uid": "u-1", "realm": "cn", "nickname": "masked",
                           "accessToken": "RAW_ACCESS_SECRET"}, fh)
            out = os.path.join(tmp, "snapshot.enc.json")
            result = snapshot.write_encrypted_snapshot(accounts, out, "correct horse battery staple")
            self.assertEqual(result["format"], snapshot.ENCRYPTED_FORMAT)
            self.assertFalse(result["metadata"]["secretsIncluded"])
            with open(out, encoding="utf-8") as fh:
                envelope = json.load(fh)
            with open(out, encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("RAW_ACCESS_SECRET", raw)
            self.assertNotIn('"realm": "cn"', raw)
            decoded = snapshot.decrypt_snapshot_envelope(envelope, "correct horse battery staple")
            self.assertEqual(decoded["accounts"]["u-1.json"]["realm"], "cn")
            self.assertEqual(decoded["accounts"]["u-1.json"]["accessToken"], "***")
            with self.assertRaises(ValueError):
                snapshot.decrypt_snapshot_envelope(envelope, "wrong password")
            tampered = dict(envelope)
            ct = bytearray(snapshot._b64decode(envelope["ciphertext"]))
            ct[0] ^= 0x01
            tampered["ciphertext"] = snapshot._b64encode(bytes(ct))
            with self.assertRaises(ValueError):
                snapshot.decrypt_snapshot_envelope(tampered, "correct horse battery staple")
            pbkdf2 = snapshot.encrypt_snapshot_payload(
                snapshot.snapshot_payload(accounts), "pw", kdf_name="pbkdf2-sha256")
            self.assertEqual(snapshot.decrypt_snapshot_envelope(pbkdf2, "pw")["mode"], "masked")


if __name__ == "__main__":
    unittest.main()
