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

## Provider metadata (2026-12-17)

- Added `provider` block to `schlen-plugin.json` and `wb_schlen_plugin.py` manifest: id `wb-proxy`, base URL `http://127.0.0.1:${PORT}/v1`, env `WB_PROXY_API_KEY`, default model `deepseek-v4.1-flash`, models `deepseek-v4.1-flash`/`deepseek-v4.1-flash-sg`, apiKeyRef `provider:wb-proxy`.

## Minimal cn OAuth login (2026-12-17)

- Plugin-mode endpoints added without restoring the legacy dashboard/password: `POST /schlen/login/start`, `GET /schlen/login/poll`, `POST /schlen/login/cancel`, `GET /schlen/accounts`.
- `/manage` now includes a minimal cn/intl OAuth login card (defaults to cn), resumes polling via localStorage, and shows only masked account summaries.
- In plugin mode, when no realm is explicitly supplied and only one realm has enabled accounts (cn in this test), `/v1/*` requests automatically select that realm.
- Verified on device 519dbac8: cn account logged in (masked nickname `181****7879`, realm cn, domain www.codebuddy.cn), account persisted in plugin `accounts/`, `/v1/chat/completions` default realm returned `OK`, log confirmed `prompt hook: client=chat ... rules=grok_to_assit_system`.

## Route table and masked snapshot (2026-12-17)

- Added `wb_schlen_routes.py`: HMAC-signed `X-Schlen-Instance` / `X-Schlen-Route-Sig` trusted route table with per-instance profile/realm/allowedModels/user-prompt-hook policy; missing/spoofed/unknown identities fall back to the restricted default route; wired into plugin-mode realm selection and prompt-hook source context.
- Added `wb_schlen_snapshot.py`: irreversible masked accounts snapshot (ZIP with `snapshot.json`, `mode=masked`, `secretsIncluded=false`) masking token/secret/password/machineId/sessionId fields; plugin endpoint `/schlen/snapshot` returns masked account data only.
- Added `tests/_test_schlen_routes_snapshot.py` (5 tests); all prompt/plugin hook tests remain green.

## Engine end-to-end via wb-proxy (2026-12-17)

- FreeHand 0.1.5: `freehand --provider openai-chat --api-base http://127.0.0.1:8788/v1 --model deepseek-v4.1-flash ... -p "Reply with exactly ENGINE_OK"` returned `ENGINE_OK` through the cn WorkBuddy account.
- OpenCode 2.5.1: `opencode run --standalone --model schlen-wb-proxy/deepseek-v4.1-flash "Reply with exactly ENGINE_OK"` returned `ENGINE_OK` through wb-proxy.
- Grok Build 1.0.45: `GROK_CONFIG_PATH` overlay did not redirect it away from xAI auth in this build; `grok -p` asked for login and with a dummy XAI_API_KEY hit api.x.ai. Needs a build/config-path follow-up.

## Not yet done

- Dashboard editor for hook rules (intentionally omitted in plugin mode; managed from ST WebView page in future).
- Source-instance route table / per-instance profile enforcement beyond hook context filters.
- Multi-instance gateway integration tests and login/upstream validation (requires user-provided WorkBuddy login test).
- Snapshot encryption/masking for `accounts/`.

## Route enforcement and encrypted snapshots (2026-12-17)

- `wb_proxy.py`: route table resolution added to `_request_realm()` ahead of `X-Realm` header; `_route_model_error()` enforces `allowedModels` on chat, responses and messages routes using both the client-facing and resolved model name; prompt-hook context now carries the signed route's `allowUserPromptHook` flag.
- `wb_prompt_hook.py`: `PromptHookContext.allow_user_prompt_hook` (default true) gates rules that target the `user` role; untrusted/default plugin routes keep user prompt rewriting disabled.
- `wb_schlen_snapshot.py`: standard-library ChaCha20-Poly1305 (RFC 8439) + scrypt/PBKDF2 encrypted snapshot envelope (`schlen-snapshot-encrypted`), CLI `--encrypt` with `SCHLEN_SNAPSHOT_PASSWORD`; plugin `GET /schlen/snapshot?encrypted=1` returns it only when the env password is configured (otherwise 400).
- Verified on device 519dbac8: signed instance route allowed (200 OK), unauthorized model rejected locally (400), spoofed signature falls back to restricted default (400), route realm wins over `X-Realm` (200 OK), encrypted snapshot roundtrip + wrong password/tamper rejection pass.