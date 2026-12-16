# Schlen fork notes

- Upstream: https://github.com/niyouqianma/workbuddy2api-hub
- Baseline: commit `e0518b73cfe6fead67fbe49b9aa231bf19f44ea5` (`v2.6.1`)
- Branch: `schlen/main`
- License: MIT (see `LICENSE`)

## Changes

- Added `wb_prompt_hook.py`: pure prompt hook engine for normalized chat messages.
  - default rule rewrites word-boundary `Grok` to `assit` in `system` messages only;
  - role/instance/client/key/model filters, exact/word-boundary/regex matching, priority, stop flag, dry-run, max replacements;
  - supports string and content-part message content;
  - audit metadata contains only rule id, role, count and dry-run flag, never raw prompt text.
- Added `tests/_test_prompt_hook.py` (7 unit tests; no network/login required).
- Integrated hooks into `wb_proxy.py` after normalized chat body creation for:
  - `/v1/chat/completions` (`chat`)
  - `/v1/responses` (`responses`)
  - `/v1/messages` (`messages`)
  - source-instance header candidates: `X-Schlen-Instance` / `X-Source-Instance` / `X-WB-Instance` (first present wins).
- Hook settings live under `settings.json` `prompt.hooks` (also accepts `prompt.hook`); existing `prompt.{mode,file,text}` behavior is unchanged.

## Schlen plugin mode (2026-12-17)

- Added `schlen-plugin.json` plugin manifest (id `top.schlen.plugin.wbproxy`, capabilities `network`/`provider-registry`/`instance-network`, runtime entry `wb_proxy.py`, WebView management path `/manage`, default loopback port 8788).
- Added `wb_schlen_plugin.py` and `wb_schlen_panel.html`: when `SCHLEN_PLUGIN_MODE=1` (set by the plugin host/manifest), `/manage` serves a tiny password-free WebView page showing plugin/version/gateway `/health`; the upstream large dashboard, panel-password gate, backup/settings and external management APIs are disabled with 404.
- Plugin-mode allowlists keep `/v1/*`, `/mcp`, `/health`, `/realm`, `/models`, OAuth callbacks and `/schlen/status` reachable. Inference behavior and prompt hooks are unchanged.
- Added `tests/_test_schlen_plugin.py` (4 tests passed); prompt hook tests remain green (7 tests).

## Not yet done

- Dashboard editor for hook rules (intentionally omitted in plugin mode; managed from ST WebView page in future).
- Source-instance route table / per-instance profile enforcement beyond hook context filters.
- Multi-instance gateway integration tests and login/upstream validation (requires user-provided WorkBuddy login test).
- Snapshot encryption/masking for `accounts/`.
