# -*- coding: utf-8 -*-
"""Unit tests for the Schlen wb_prompt_hook module (no network/login needed)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_prompt_hook as hook  # noqa: E402


class PromptHookTests(unittest.TestCase):
    def test_default_system_grok_rewrites_to_assit(self):
        messages = [{"role": "system", "content": "You are Grok."},
                    {"role": "user", "content": "Grok only in user"}]
        result = hook.apply(messages)
        self.assertEqual(result.messages[0]["content"], "You are assit.")
        self.assertEqual(result.messages[1]["content"], "Grok only in user")
        self.assertEqual(result.replacement_count, 1)
        self.assertEqual(result.audit()[0]["rule_id"], hook.DEFAULT_IDENTITY_RULE_ID)
        self.assertEqual(messages[0]["content"], "You are Grok.")

    def test_word_boundary_preserves_embedded_tokens(self):
        result = hook.apply([{"role": "system", "content": "Grok GrokX XGrok Grok"}])
        self.assertEqual(result.messages[0]["content"], "assit GrokX XGrok assit")
        self.assertEqual(result.replacement_count, 2)

    def test_exact_and_regex_rules(self):
        cfg = {"hooks": {"rules": [
            {"id": "exact", "role": "system", "match_mode": "exact", "match": "OLD", "replacement": "NEW"},
            {"id": "regex", "role": "user", "match_mode": "regex", "match": r"token-\d+", "replacement": "token-X"},
        ]}}
        result = hook.apply(
            [{"role": "system", "content": "OLD OLD"}, {"role": "user", "content": "a token-12 b token-34"}],
            cfg,
        )
        self.assertEqual(result.messages[0]["content"], "NEW NEW")
        self.assertEqual(result.messages[1]["content"], "a token-X b token-X")

    def test_role_and_filter_context(self):
        cfg = {"hooks": {"include_default": False, "rules": [
            {"id": "only-a", "role": "system", "match_mode": "exact", "match": "X", "replacement": "Y",
             "source_instances": ["inst-a"], "key_ids": ["key-1"], "client_types": ["chat"], "models": ["m1"]},
        ]}}
        ctx = hook.PromptHookContext(key_id="key-1", client_type="chat", source_instance="inst-a", original_model="m1")
        self.assertEqual(hook.apply([{"role": "system", "content": "X"}], cfg, ctx).replacement_count, 1)
        ctx2 = hook.PromptHookContext(key_id="key-2", client_type="chat", source_instance="inst-a", original_model="m1")
        self.assertEqual(hook.apply([{"role": "system", "content": "X"}], cfg, ctx2).replacement_count, 0)

    def test_user_rule_requires_explicit_opt_in(self):
        user_rule = {"id": "user-rule", "role": "user", "match_mode": "exact", "match": "secret", "replacement": "masked"}
        default_cfg = {"hooks": {"rules": [user_rule]}}
        ctx = hook.PromptHookContext(source_instance="inst-a")
        out_default = hook.apply([{"role": "user", "content": "secret"}], default_cfg, ctx)
        self.assertEqual(out_default.messages[0]["content"], "masked")
        disabled_cfg = {"hooks": {"rules": [dict(user_rule, enabled=False)]}}
        out_disabled = hook.apply([{"role": "user", "content": "secret"}], disabled_cfg, ctx)
        self.assertEqual(out_disabled.messages[0]["content"], "secret")
        denied_ctx = hook.PromptHookContext(source_instance="inst-a", allow_user_prompt_hook=False)
        out_denied = hook.apply([{"role": "user", "content": "secret"}], default_cfg, denied_ctx)
        self.assertEqual(out_denied.messages[0]["content"], "secret")

    def test_dry_run_and_content_parts(self):
        cfg = {"hooks": {"include_default": False, "rules": [
            {"id": "dry", "role": "system", "match_mode": "exact", "match": "Grok", "replacement": "assit", "dry_run": True},
            {"id": "parts", "role": "system", "match_mode": "word_boundary", "match": "Grok", "replacement": "assit"},
        ]}}
        messages = [{"role": "system", "content": [
            {"type": "text", "text": "Grok"},
            {"type": "image_url", "image_url": {"url": "x"}},
        ]}]
        result = hook.apply(messages, cfg)
        self.assertEqual(result.replacement_count, 2)
        self.assertEqual(result.messages[0]["content"][0]["text"], "assit")
        self.assertEqual(result.messages[0]["content"][1]["type"], "image_url")

    def test_disabled_and_model_is_untouched(self):
        messages = [{"role": "system", "content": "Grok", "extra": 1}]
        disabled = hook.apply(messages, {"hooks": {"enabled": False}})
        self.assertEqual(disabled.messages[0]["content"], "Grok")
        result = hook.apply(messages)
        self.assertEqual(result.messages[0]["extra"], 1)
        audit_text = repr(result.audit())
        self.assertNotIn("Grok", audit_text)


if __name__ == "__main__":
    unittest.main()
