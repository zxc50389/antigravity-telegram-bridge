# 🤖 antigravity-telegram-bridge

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://img.shields.io/badge/tests-180%20passed-brightgreen.svg)](./tests)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)
[![systemd](https://img.shields.io/badge/supervisor-systemd--user-lightgrey.svg)](https://systemd.io/)
[![CLI](https://img.shields.io/badge/backend-Antigravity%20%28agy%29-ff69b4.svg)](https://antigravity.google)

Chat with the [Antigravity CLI](https://antigravity.google) (`agy`) from Telegram.

Forked from `hah23255/kimi-to-im` and adapted to drive Google's `agy` CLI instead of the `kimi` CLI. Each Telegram chat gets its own `agy` project/working directory so sessions persist across messages while staying isolated from one another.

**Self-hosted · single-user / trusted-group · Python · systemd-supervised · webhook-ready**

---

### What it is
A Telegram bridge daemon for the Google Antigravity CLI (`agy`), allowing persistent, isolated code editing sessions over Telegram chats. Version: `0.2.2`.

### Features
| Feature | Status |
|---|---|
| Telegram ↔ `agy` messaging (persistent `stream-json` worker pool + live throttled progress streaming, idle TTL & auto-respawn) | ✅ |
| Per-chat project isolation (`--new-project` / `--continue`) + managed `GEMINI.md` (`agy.system_prompt`) sync | ✅ |
| Dynamic `agy models` sync + inline keyboards (`/model`, `/mode`, `/settings`, `/reset`) | ✅ |
| Compact HTML `/usage` quota progress bars with reset countdown | ✅ |
| Auto-compaction threshold (`AGY_CLI_AUTO_COMPACT_OVERRIDE`) & custom `--settings` JSON | ✅ |
| Photo + document upload with strictest-wins MIME & longest-extension routing (`pass`/`warn`/`hold`/`block`) + post-download size check | ✅ |
| Outbound image delivery via per-chat `.bridge-outbox/` (`sendPhoto` with `sendDocument` fallback, archive to `.sent/`, auto-cleanup) | ✅ |
| Group chat support: strict `@bot` mention filtering (including replies) via `group_require_mention`, trusted-group member access (`group_allow_all_members`), replied media ingestion, threaded replies & `/id` | ✅ |
| Non-blocking background FIFO turn queue with owner priority (commands & callbacks stay responsive during long turns) | ✅ |
| Per-user monotonic sliding-window rate limiting | ✅ |
| Memory health gate (daemon + persistent worker RSS) with HTTP `503` degraded status & automatic self-restart | ✅ |
| Clean subprocess lifecycle management + secret stripping across all child processes (`CREDENTIALS_DIRECTORY` supported) | ✅ |
| Per-chat isolated OKF v0.1 memory layer (`okf_memory/`) | ✅ |
| Webhook mode with `127.0.0.1` default bind, constant-time secret-token verification & chunked encoding support | ✅ |
| Health endpoint (`/health`) and Prometheus metrics (`/metrics`) | ✅ |
| `systemd --user` service + `agy` plugin tool (`bridge start/stop/status/logs/setup`) | ✅ |
| Full pytest suite (180 tests, 100% pass) | ✅ |

### Quickstart

You need: Linux with `systemd --user`, Python ≥3.11, `uv`, a working `agy` CLI on `PATH`, and an authenticated `agy` session.

1. **Get a Telegram bot token** from [@BotFather](https://t.me/BotFather).
2. **Get your Telegram user ID** from [@userinfobot](https://t.me/userinfobot).
3. **Authenticate `agy` once** in a terminal:
   ```bash
   agy
   # complete the browser OAuth flow
   ```
4. **Install and verify the bridge.**
   ```bash
   git clone https://github.com/zxc50389/antigravity-telegram-bridge.git \
     ~/.gemini/extensions/antigravity-telegram-bridge
   cd ~/.gemini/extensions/antigravity-telegram-bridge
   ./install.sh
   cp config.example.json config.json
   chmod 600 config.json
   $EDITOR config.json   # fill bot_token + allowed_user_ids

   # Pre-flight self-check (validates config, agy CLI, auth dir, and Telegram token)
   echo '{"action":"setup"}' | .venv/bin/python -m src.control

   # Optional: keep user service running after logout
   loginctl enable-linger "$USER"

   systemctl --user start antigravity-telegram-bridge.service
   ```

For the full step-by-step guide see `docs/deployment.md`. Day-to-day operations are in `docs/operations.md`.

### Configuration
```json
{
  "telegram": {
    "bot_token": "1234567890:...",
    "allowed_user_ids": [123456789],
    "admin_user_ids": [123456789],
    "allowed_chat_ids": [],
    "group_require_mention": false,
    "group_allow_all_members": false
  },
  "agy": {
    "chats_root": "",
    "default_workdir": "",
    "model": "gemini-4-neon-high",
    "mode": "code",
    "auto_compact": "200K",
    "model_prefixes": ["gemini-4-", "gemini-pro-orchestrator"],
    "stream_mode": true,
    "settings": {},
    "system_prompt": ""
  },
  "safety": {
    "media": {
      "max_photo_bytes": 20971520,
      "max_file_bytes": 52428800,
      "default_routing": "block",
      "categories": {
        "text": {
          "mime_types": ["text/*"],
          "extensions": [".txt", ".md", ".py", ".json"],
          "max_size_bytes": 10485760,
          "routing": "pass"
        }
      }
    },
    "queue": {
      "max_depth": 10,
      "max_per_user": 5,
      "cooldown_seconds": 2
    },
    "memory": {
      "limit_bytes": 805306368,
      "check_interval_loops": 30
    },
    "inbox": {
      "max_age_hours": 24,
      "max_total_bytes": 524288000
    }
  }
}
```

#### Key `telegram` Options
| Key | Default | Description |
|---|---|---|
| `bot_token` | *(required)* | Bot token from `@BotFather` (overridden by `CREDENTIALS_DIRECTORY/tg_bot_token` or `AGY_TELEGRAM_BOT_TOKEN`). |
| `allowed_user_ids` | *(required, non-empty)* | Trusted Telegram user IDs for bot access and local chat controls. |
| `admin_user_ids` | First allowed user | Non-empty subset of `allowed_user_ids`. Only these users can use `/settings`, change the global agent, models and mode, or tap settings buttons. Telegram group admin status grants no extra access. |
| `allowed_chat_ids` | `[]` | Optional chat ID allowlist (e.g. negative group chat IDs `-100...`). When `group_allow_all_members` is `true`, listing negative group IDs keeps private DMs working for `allowed_user_ids`. |
| `group_require_mention` | `false` | When `true`, group/supergroup messages (including direct replies to the bot) are ignored unless they explicitly mention `@bot` or `/cmd@bot`. Private DMs still respond directly. |
| `group_allow_all_members` | `false` | When `true`, any member inside a group listed in `allowed_chat_ids` can `@bot` to chat or generate images (while non-whitelisted groups stay blocked, and empty `allowed_chat_ids` falls back to `allowed_user_ids`). |

#### Key `agy` Options
| Key | Default | Description |
|---|---|---|
| `chats_root` | `~/.antigravity/bridge/chats` | Root directory where per-chat workspaces (`<chat_id>/`) are created. |
| `model` | `""` (`gemini-4-neon-high`) | Default model slug for all chats (overridable globally via `/model`). |
| `mode` | `"code"` | `"code"` (`--mode accept-edits`) or `"plan"` (`--mode plan --sandbox`). |
| `auto_compact` | `""` | Passed to `agy` as `AGY_CLI_AUTO_COMPACT_OVERRIDE` (e.g. `"200K"`, `"50%"`). |
| `model_prefixes` | `[]` | Optional prefix allowlist when syncing models from `agy models`. |
| `stream_mode` | `true` | Keep a warm `stream-json` worker per chat with live Telegram streaming edits (`false` falls back to one-shot `agy -p`). |
| `settings` | `{}` | Inline JSON object passed to `agy --settings`. |
| `system_prompt` | `""` | Synced into `{chat_dir}/GEMINI.md` inside a managed comment block (preserving user notes outside the markers). |
| `default_workdir` | `""` | Retained for backwards config compatibility (unused; workspaces are scoped under `chats_root`). |

#### Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `CREDENTIALS_DIRECTORY` | *(unset)* | Systemd credentials dir; reads `tg_bot_token` with highest precedence over env and `config.json`. |
| `AGY_TELEGRAM_BOT_TOKEN` | *(unset)* | Bot token override (stripped from all `agy` child processes). |
| `AGY_BRIDGE_CONFIG` | `./config.json` | Custom path to `config.json` (honored by both daemon and `src.control`). |
| `AGY_BRIDGE_STATE` | `~/.antigravity/bridge/state.json` | Custom path to persisted state file. |
| `AGY_BIN` | `agy` | Custom path to the `agy` binary. |
| `AGY_BRIDGE_HEALTH_PORT` | `9099` | Port for `/health` and `/metrics` on `127.0.0.1`. |
| `AGY_BRIDGE_MEMORY_LIMIT` | `805306368` (768 MiB) | Default RSS limit before `safety.memory.limit_bytes` is applied. |
| `CTI_WEBHOOK_URL` | `""` | Public HTTPS webhook URL; enables webhook mode when non-empty. |
| `CTI_WEBHOOK_HOST` | `127.0.0.1` | Bind address for the local webhook HTTP server (set explicitly if proxied from another host). |
| `CTI_WEBHOOK_PORT` | `8080` | Bind port for the local webhook HTTP server. |
| `CTI_WEBHOOK_SECRET` | *(derived SHA-256)* | Secret verified via `X-Telegram-Bot-Api-Secret-Token` (stripped from child processes). |

### Group Chats & Outbound Images
* **Group Chat Behavior**:
  * Enable `group_require_mention: true` so the bot only responds when explicitly mentioned with `@bot` or `/cmd@bot` (even when replying to the bot's own messages).
  * In `@BotFather`, enable `/setjoingroups` and disable `/setprivacy` (or make the bot a group admin) so `@bot` mentions are delivered to the bridge.
  * Send `/id@your_bot` in the group to print the group's negative `Chat ID`, then add it to `telegram.allowed_chat_ids`.
  * Group turns automatically prefix prompts with the sanitized speaker name (`[Name] ...`), reply in-thread (`reply_to_message_id`), deduplicate queue entries per `(chat_id, user_id)`, redact other chats in `/queue`, and restrict mutating commands & settings callbacks to `allowed_user_ids`.
* **Outbound Images (`.bridge-outbox/`) & Replied Media**:
  * Any regular image (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`) written into `{chat_dir}/.bridge-outbox/` during a successful turn is automatically sent back to Telegram (`sendPhoto` up to 10 MiB with `sendDocument` fallback, up to 10 images/turn) and archived to `.bridge-outbox/.sent/` to prevent duplicates.
  * Pending outbox files from failed/timed-out turns are archived before the next turn so stale images never leak into unrelated replies.
  * Replying to an earlier photo or document with `@bot ...` automatically ingests the replied attachment (`[Replied Photo: ...]` / `[Replied File: ...]`) through the same `safety.media` policy — useful for iterative image editing with `agy`'s built-in `image-generator` subagent.

### Text Commands
* `/agent [agy|codex]` — Choose an agent with buttons or by name *(settings admins only)*. One selection applies to all groups and private chats from the next turn, including new chats. New installations default to agy. On upgrade, the first configured settings admin with an existing private chat supplies the initial settings. Sessions are separate, but both agents share the chat workspace. Install and sign in to the Codex CLI under the bridge account. The service uses `codex` on PATH or `CODEX_BIN`. Codex returns the final reply, and uses a read-only sandbox in Plan mode or workspace-write in Code mode by default. Setting `codex.sandbox` to `false` runs Code mode with `danger-full-access`. All authorized chat participants can then trigger commands with the bridge account’s filesystem and network access. Plan remains read-only.
* `/model [model_id]` — Pick an agy model or set the global Codex reasoning effort. Codex is pinned to `gpt-6.3-astra`. Use the buttons or `/model high` to select `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, or `persistent`. `/model default` restores `medium`. The existing turn timeout still applies *(settings admins only)*
* `/mode [code|plan]` — Switch all chats between Code (`accept-edits`) and Plan (read-only `--sandbox`) mode *(settings admins only)*
* `/usage` — Show remaining quota and reset times for the current agent. `/usege` is also accepted.
* `/settings` — Inline control panel (agent, model, mode, reset) *(settings admins only)*
* `/status` / `/info` — Current chat & bridge session summary
* `/id` — Show current chat ID and user ID (handy for whitelisting group chats)
* `/reset` — Start a fresh session with the selected agent for this chat *(group: admin-only)*
* `/image [on|off]` — Show or toggle photo processing for this chat *(toggle in group: admin-only)*
* `/files` — List recent inbox uploads
* `/files clean` — Purge all inbox files for this chat *(group: admin-only)*
* `/queue` — Show live turn queue status (redacts other chats' previews)
* `/compact` — Show configured `auto_compact` threshold
* `/start` / `/help` — Welcome and usage help

### Architecture Mapping
```mermaid
flowchart LR
    User(["📱 You on Telegram"])
    TG["Telegram Bot API"]
    Bridge["bridge daemon<br/>Python / systemd --user"]
    Queue["Non-blocking FIFO Queue<br/>+ Owner Priority"]
    Pool["AgyWorkerPool<br/>persistent stream-json<br/>(or one-shot agy -p)"]
    Workspace["chats/{chat_id}/<br/>GEMINI.md · okf_memory/ · .bridge-inbox/ · .bridge-outbox/"]
    State[("state.json<br/>atomic chat state")]
    Health["health + metrics<br/>127.0.0.1:9099"]

    User -->|message / photo / file| TG
    TG -->|long-poll / webhook| Bridge
    Bridge -->|commands & callbacks| TG
    Bridge -->|turns| Queue
    Queue -->|NDJSON stream-json| Pool
    Pool <-->|cwd & rules| Workspace
    Pool -->|live tool/text StreamEvents| Bridge
    Bridge -->|throttled editMessageText / sendMessage / sendPhoto| TG
    TG -->|reply| User
    Bridge <-->|read/write| State
    Bridge -->|/health /metrics| Health
```

### Fault Handling Manual
| Status / Error | Root Cause | Mitigation |
| :--- | :--- | :--- |
| `ModuleNotFoundError: No module named 'httpx'` | The daemon was started using the global python binary instead of the local virtual environment `.venv`. | Ensure the systemd unit or script runs within the project's virtual environment (`.venv/bin/python`). |
| Unauthorized / Token Rejected | The Telegram Bot API token is incorrect, expired, or blocked. | Check `CREDENTIALS_DIRECTORY/tg_bot_token`, `AGY_TELEGRAM_BOT_TOKEN`, or `config.json`. |
| Access Denied (User ID Whitelist) | The Telegram user ID sending messages is not in `allowed_user_ids` (or chat not in `allowed_chat_ids`). | Add your user ID from `@userinfobot` to `config.json` and restart the daemon. |
| `systemd --user` service fails or stops on logout | Missing user lingering for `systemd --user`. | Run `loginctl enable-linger "$USER"` so user session daemons persist when logged out. |
| Webhook unreachable from reverse proxy | Since `v0.2.1`, the webhook server defaults to `127.0.0.1` instead of `0.0.0.0`. | Keep your TLS reverse proxy (Nginx/Caddy) on the same host, or explicitly set `CTI_WEBHOOK_HOST`. |
| Webhook verification fails (`403`) | Mismatched `X-Telegram-Bot-Api-Secret-Token` header. | Verify `CTI_WEBHOOK_SECRET` (or the derived secret token) matches what was registered with `setWebhook`. |
| `/health` returns `503 Service Unavailable` (`degraded`) | Combined daemon + persistent worker RSS exceeded `safety.memory.limit_bytes`. | The daemon first evicts LRU idle workers to reclaim memory; if RSS remains above limit, it triggers an automatic non-zero self-restart (`exit 1`) for `systemd` recovery. Tune `safety.memory.limit_bytes` (e.g. `1610612736` / 1.5 GiB for multi-chat setups) if needed. |
| Bot ignores `@bot` messages in a group | BotFather Privacy Mode is still enabled, the group ID is missing from `allowed_chat_ids`, or the message lacked an explicit `@bot` mention. | In `@BotFather` run `/setprivacy` → `Disable` (or make the bot a group admin), run `/id@bot` in the group, add the negative chat ID to `allowed_chat_ids`, and restart. |
| Chat directory traversal error | A tampered `state.json` referenced a path outside `chats_root`. | Clean `state.json` and ensure entries remain direct `<chat_id>` subdirectories under `chats_root`. |

### Common Issues & Golden Rules
* **Golden Rule 1: Default-Deny Access Control.** Always whitelist allowed user/chat IDs. Never run public-facing bridges without a strict filter list to prevent code execution by unauthorized users.
* **Golden Rule 2: Virtual Environment Isolation.** Always execute the daemon and tools inside `.venv/` to prevent package version conflicts and runtime import issues.
* **Golden Rule 3: Webhook Local-Bind & Secret-Token Protection.** Terminate TLS at a reverse proxy in front of `127.0.0.1` and always enforce `X-Telegram-Bot-Api-Secret-Token` verification on incoming requests.
* **Golden Rule 4: Systemd User Session Lingering.** Always verify that `loginctl enable-linger` is active for the target user, guaranteeing the bridge daemon persists across terminal logouts.
