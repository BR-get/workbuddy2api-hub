# -*- coding: utf-8 -*-
"""Tests for Schlen plugin-mode route gating (no network/login needed)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_schlen_plugin as plugin  # noqa: E402


class SchlenPluginModeTests(unittest.TestCase):
    def test_manifest_is_self_describing(self):
        m = plugin.manifest()
        self.assertEqual(m["id"], "top.schlen.plugin.wbproxy")
        self.assertEqual(m["management"]["type"], "webview")
        self.assertEqual(m["management"]["path"], "/manage")
        self.assertIn("provider-registry", m["capabilities"])
        self.assertFalse(m["management"]["public"])
        manifest_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            plugin.MANIFEST_FILE,
        )
        self.assertTrue(os.path.isfile(manifest_path))

    def test_plugin_get_paths(self):
        for path in ("/manage", "/schlen/status", "/schlen/accounts", "/schlen/snapshot", "/schlen/login/poll",
                     "/health", "/v1/models", "/v1/chat/completions", "/realm", "/oauth/callback"):
            self.assertTrue(plugin.is_plugin_get_allowed(path), path)
        for path in ("/dashboard", "/ui", "/api/external/keys",
                     "/api/external/call-records", "/codearts/accounts",
                     "/raccoon/accounts/export"):
            self.assertFalse(plugin.is_plugin_get_allowed(path), path)

    def test_plugin_post_paths(self):
        for path in ("/v1/chat/completions", "/v1/responses", "/v1/messages",
                     "/v1/accounts/authorize", "/mcp", "/schlen/login/start", "/schlen/login/cancel"):
            self.assertTrue(plugin.is_plugin_post_allowed(path), path)
        for path in ("/settings/data-backup/import", "/api/external/keys",
                     "/codearts/accounts", "/panel/password"):
            self.assertFalse(plugin.is_plugin_post_allowed(path), path)

    def test_panel_file_exists(self):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(os.path.isfile(os.path.join(base, plugin.PANEL_FILE)))


if __name__ == "__main__":
    unittest.main()
