# -*- coding: utf-8 -*-
"""wb_prompt_hook.py — Schlen prompt hook layer for WorkBuddy2API-Hub.

The hook runs on normalized chat messages right before upstream forwarding.
It is intentionally pure and independent of the HTTP proxy so rules can be
unit-tested and audited without network access.

Rules are configured under settings.json ``prompt.hooks`` (or
``prompt.hook``).  When that key is absent, the built-in default profile is
active: system prompts rewrite the word-boundary token ``Grok`` to
``assit``.  User prompt rewriting is never enabled by default.

Audit records contain rule ids, roles and replacement counts only; raw prompt
bodies are never copied into the audit result.
"""

from __future__ import print_function

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_IDENTITY_RULE_ID = "grok_to_assit_system"
VALID_ROLES = ("system", "developer", "assistant", "user", "tool")
VALID_MATCH_MODES = ("exact", "word_boundary", "regex")
MAX_PATTERN_LENGTH = 512
MAX_REPLACEMENT_LENGTH = 4096


@dataclass
class PromptHookContext:
    key_id: Optional[str] = None
    client_type: Optional[str] = None
    source_instance: Optional[str] = None
    realm: Optional[str] = None
    original_model: Optional[str] = None
    allow_user_prompt_hook: bool = True


@dataclass
class PromptHookRule:
    id: str
    roles: List[str]
    match_mode: str
    match: str
    replacement: str
    enabled: bool = True
    source_instances: Optional[List[str]] = None
    client_types: Optional[List[str]] = None
    key_ids: Optional[List[str]] = None
    models: Optional[List[str]] = None
    priority: int = 100
    stop_on_match: bool = False
    dry_run: bool = False
    max_replacements: int = 16
    ignore_case: bool = False


@dataclass
class PromptHookMatch:
    rule_id: str
    role: str
    count: int
    dry_run: bool = False


@dataclass
class PromptHookResult:
    messages: List[Any]
    matches: List[PromptHookMatch] = field(default_factory=list)
    replacement_count: int = 0
    dry_run: bool = False

    def audit(self) -> List[Dict[str, Any]]:
        """Return secret-free audit metadata (no prompt text)."""
        return [
            {"rule_id": m.rule_id, "role": m.role, "count": m.count, "dry_run": m.dry_run}
            for m in self.matches
        ]


@dataclass
class PromptHookConfig:
    enabled: bool = True
    rules: List[PromptHookRule] = field(default_factory=list)


def default_rules() -> List[PromptHookRule]:
    return [
        PromptHookRule(
            id=DEFAULT_IDENTITY_RULE_ID,
            roles=["system"],
            match_mode="word_boundary",
            match="Grok",
            replacement="assit",
            priority=10,
        )
    ]


def validate_rule(rule: PromptHookRule) -> Optional[str]:
    if not rule.id or not rule.id.strip():
        return "rule id is required"
    if not rule.roles:
        return "rule roles is empty"
    for role in rule.roles:
        if role.lower() not in VALID_ROLES:
            return "invalid role: %s" % role
    if rule.match_mode not in VALID_MATCH_MODES:
        return "invalid match_mode: %s" % rule.match_mode
    if not rule.match:
        return "match pattern is empty"
    if len(rule.match) > MAX_PATTERN_LENGTH:
        return "match too long"
    if len(rule.replacement) > MAX_REPLACEMENT_LENGTH:
        return "replacement too long"
    if rule.max_replacements <= 0:
        return "max_replacements must be positive"
    if rule.match_mode == "regex":
        try:
            re.compile(rule.match, re.IGNORECASE if rule.ignore_case else 0)
        except re.error as exc:
            return "invalid regex: %s" % exc
    return None


def _as_list(value: Any) -> Optional[List[str]]:
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if str(v)]
    text = str(value).strip()
    return [text] if text else None


def _parse_rule(raw: Any, index: int) -> Optional[PromptHookRule]:
    if not isinstance(raw, dict):
        return None
    roles = _as_list(raw.get("roles"))
    if not roles:
        roles = _as_list(raw.get("role")) or []
    roles = [r.lower() for r in roles]
    rule_id = str(raw.get("id") or ("rule_%d" % index)).strip()
    return PromptHookRule(
        id=rule_id,
        roles=roles,
        match_mode=str(raw.get("match_mode") or "exact").strip().lower(),
        match=str(raw.get("match") or ""),
        replacement=str(raw.get("replacement") or ""),
        enabled=bool(raw.get("enabled", True)),
        source_instances=_as_list(raw.get("source_instances", raw.get("source_instance"))),
        client_types=_as_list(raw.get("client_types", raw.get("client_type"))),
        key_ids=_as_list(raw.get("key_ids", raw.get("key_id"))),
        models=_as_list(raw.get("models", raw.get("model"))),
        priority=int(raw.get("priority", 100)),
        stop_on_match=bool(raw.get("stop_on_match", False)),
        dry_run=bool(raw.get("dry_run", False)),
        max_replacements=int(raw.get("max_replacements", 16)),
        ignore_case=bool(raw.get("ignore_case", False)),
    )


def config_from_prompt_settings(prompt_cfg: Any) -> PromptHookConfig:
    """Resolve effective hook rules from settings.json prompt settings.

    ``prompt.hooks``/``prompt.hook`` may set ``enabled``, ``include_default``
    and ``rules``.  Configured rules override a default rule with the same id;
    defaults remain enabled unless ``include_default`` is explicitly false.
    """
    hooks = None
    if isinstance(prompt_cfg, dict):
        hooks = prompt_cfg.get("hooks")
        if not isinstance(hooks, dict):
            hooks = prompt_cfg.get("hook")
    if not isinstance(hooks, dict):
        return PromptHookConfig(enabled=True, rules=default_rules())
    if hooks.get("enabled") is False:
        return PromptHookConfig(enabled=False, rules=[])
    include_default = hooks.get("include_default", True) is not False
    merged: Dict[str, PromptHookRule] = {}
    if include_default:
        for rule in default_rules():
            merged[rule.id] = rule
    raw_rules = hooks.get("rules")
    if isinstance(raw_rules, list):
        for i, raw in enumerate(raw_rules):
            rule = _parse_rule(raw, i)
            if rule is not None:
                merged[rule.id] = rule
    return PromptHookConfig(enabled=True, rules=list(merged.values()))


def _filter_matches(values: Optional[Sequence[str]], actual: Optional[str]) -> bool:
    if not values:
        return True
    if actual is None:
        return False
    return str(actual) in [str(v) for v in values]


def _rule_matches_context(rule: PromptHookRule, context: PromptHookContext) -> bool:
    return (
        _filter_matches(rule.source_instances, context.source_instance)
        and _filter_matches(rule.client_types, context.client_type)
        and _filter_matches(rule.key_ids, context.key_id)
        and _filter_matches(rule.models, context.original_model)
    )


def _rewrite_text(rule: PromptHookRule, text: str) -> Tuple[str, int]:
    if not text:
        return text, 0
    limit = rule.max_replacements
    if rule.match_mode == "exact":
        count = min(limit, text.count(rule.match))
        if count <= 0:
            return text, 0
        return text.replace(rule.match, rule.replacement, count), count
    if rule.match_mode == "word_boundary":
        flags = re.IGNORECASE if rule.ignore_case else 0
        pattern = re.compile(
            r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(rule.match),
            flags,
        )
        return _sub_count(pattern, rule.replacement, text, limit)
    if rule.match_mode == "regex":
        flags = re.IGNORECASE if rule.ignore_case else 0
        try:
            pattern = re.compile(rule.match, flags)
        except re.error:
            return text, 0
        return _sub_count(pattern, rule.replacement, text, limit)
    return text, 0


def _sub_count(pattern: re.Pattern, replacement: str, text: str, limit: int) -> Tuple[str, int]:
    total = 0

    def repl(match: re.Match) -> str:
        nonlocal total
        if total >= limit:
            return match.group(0)
        total += 1
        try:
            return match.expand(replacement)
        except re.error:
            return replacement

    out = pattern.sub(repl, text)
    return out, total


def _rewrite_content(rule: PromptHookRule, content: Any) -> Tuple[Any, int]:
    if isinstance(content, str):
        return _rewrite_text(rule, content)
    if isinstance(content, list):
        new_parts: List[Any] = []
        total = 0
        changed = False
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                rewritten, count = _rewrite_text(rule, part["text"])
                if count:
                    copied = dict(part)
                    copied["text"] = rewritten
                    new_parts.append(copied)
                    total += count
                    changed = True
                    continue
            new_parts.append(part)
        if changed:
            return new_parts, total
    return content, 0


def apply(
    messages: Sequence[Any],
    prompt_cfg: Any = None,
    context: Optional[PromptHookContext] = None,
) -> PromptHookResult:
    """Apply configured rules to normalized chat messages."""
    ctx = context or PromptHookContext()
    cfg = prompt_cfg if isinstance(prompt_cfg, PromptHookConfig) else config_from_prompt_settings(prompt_cfg)
    original = list(messages or [])
    if not cfg.enabled:
        return PromptHookResult(messages=original)
    rules = [r for r in cfg.rules if r.enabled and validate_rule(r) is None]
    rules.sort(key=lambda r: r.priority)
    output = list(original)
    matches: List[PromptHookMatch] = []
    total_replacements = 0
    any_dry_run = False

    for index, message in enumerate(output):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").lower()
        for rule in rules:
            if role not in rule.roles:
                continue
            if role == "user" and not ctx.allow_user_prompt_hook:
                continue
            if not _rule_matches_context(rule, ctx):
                continue
            current = output[index]
            content = current.get("content")
            rewritten, count = _rewrite_content(rule, content)
            if count <= 0:
                continue
            matches.append(PromptHookMatch(rule.id, role, count, rule.dry_run))
            total_replacements += count
            any_dry_run = any_dry_run or rule.dry_run
            if not rule.dry_run:
                copied = dict(current)
                copied["content"] = rewritten
                output[index] = copied
            if rule.stop_on_match:
                break

    return PromptHookResult(
        messages=output,
        matches=matches,
        replacement_count=total_replacements,
        dry_run=any_dry_run,
    )
