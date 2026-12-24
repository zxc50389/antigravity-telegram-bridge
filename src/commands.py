"""Bridge command handlers — text slash commands and inline-keyboard callbacks."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import inspect
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.agy_runner import build_safe_env
from src.codex_info import codex_info
from src.media import clean_inbox, list_inbox
from src.state import AGENTS, CODEX_EFFORTS, CODEX_MODEL, DEFAULT_CODEX_EFFORT, is_valid_model
from src.telegram import InlineKeyboard, is_authorized_user, is_group_chat

if TYPE_CHECKING:
    from src.config import Config
    from src.daemon import _TelegramLike
    from src.state import ChatState, State
    from src.telegram import CallbackQuery, InboundMessage

LOG = logging.getLogger("antigravity_telegram_bridge")
DEFAULT_MODEL = "gemini-4-neon-high"

MODEL_CHOICES: tuple[str, ...] = (
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
    "gemini-4-argon-high",
    "gemini-4-argon-medium",
    "gemini-4-argon-low",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-argon",
)
MODE_CHOICES: tuple[tuple[str, str], ...] = (
    ("code", "Code (auto)"),
    ("plan", "Plan (read-only sandbox)"),
)
BOT_COMMANDS: tuple[dict[str, str], ...] = (
    {"command": "agent", "description": "Choose agy or Codex for all chats"},
    {"command": "model", "description": "Pick an agy model or Codex reasoning effort"},
    {"command": "usage", "description": "Show quota for the current agent"},
    {"command": "reset", "description": "Start a fresh session"},
)
_DEFAULT_TOKEN = "_DEFAULT"
_ACTIVE_MODEL_CHOICES: tuple[str, ...] = MODEL_CHOICES


def get_model_choices() -> tuple[str, ...]:
    """Return the active list of selectable models (dynamic if refreshed, else fallback)."""
    return _ACTIVE_MODEL_CHOICES


def parse_agy_models_output(raw: str, prefixes: list[str] | None = None) -> tuple[str, ...]:
    """Parse `agy models` stdout into deduplicated model slugs, optionally filtered by prefix."""
    found: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        slug = stripped.split()[0]
        if not is_valid_model(slug) or slug in seen:
            continue
        if prefixes and not any(slug.startswith(p) for p in prefixes):
            continue
        seen.add(slug)
        found.append(slug)
    return tuple(found)


def refresh_model_choices(
    agy_path: str = "agy",
    prefixes: list[str] | None = None,
) -> tuple[str, ...]:
    """Query `agy models` and update the active model list. Falls back on failure."""
    global _ACTIVE_MODEL_CHOICES
    resolved = shutil.which(agy_path) or agy_path
    try:
        res = subprocess.run(
            [resolved, "models"],
            env=build_safe_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if res.returncode == 0:
            parsed = parse_agy_models_output(res.stdout, prefixes=prefixes)
            if parsed:
                _ACTIVE_MODEL_CHOICES = parsed
                return _ACTIVE_MODEL_CHOICES
        else:
            LOG.warning("agy models exited %d: %s", res.returncode, res.stderr.strip())
    except Exception as err:
        LOG.warning("refresh_model_choices failed: %s", err)
    return _ACTIVE_MODEL_CHOICES

WELCOME_TEXT = (
    "👋 Welcome! I'm your Antigravity bridge bot.\n\n"
    "Send me any message and I'll forward it to the selected agent. "
    "Each chat has its own session that persists across messages.\n\n"
    "Commands: /start · /help · /status · /settings · /agent · /model · /mode · /reset"
)

HELP_TEXT = (
    "📖 Antigravity Bridge Help\n\n"
    "Send any text to chat with agy or Codex.\n\n"
    "Commands:\n"
    "/status   — read-only system + chat summary\n"
    "/settings — control panel with buttons\n"
    "/agent [agy|codex] — choose an agent for all chats\n"
    "/model    — pick an agy model or Codex 6.3 reasoning effort\n"
    "/usage    — show current agent quota\n"
    "/mode     — pick a mode (Code or Plan)\n"
    "/reset    — fresh session for this chat\n"
    "/info     — same as /status\n"
    "/image on|off — toggle photo processing\n"
    "/files    — list recent uploads\n"
    "/start, /help — these messages\n\n"
    "Only settings admins can change the agent, model and mode for all chats."
)


@dataclass(frozen=True)
class BridgeReply:
    """Daemon's structured reply: text, optional inline keyboard, optional toast."""

    text: str
    keyboard: InlineKeyboard | None = None
    toast: str = ""
    parse_mode: str | None = None


def _effective_model(cs: "ChatState", cfg: "Config") -> tuple[str, str]:
    if cs.agent == "codex":
        return CODEX_MODEL, "fixed"
    if cs.model:
        return cs.model, "global"
    if cfg.agy.model:
        return cfg.agy.model, "config"
    return DEFAULT_MODEL, "default"


def _effective_mode(cs: "ChatState", cfg: "Config") -> tuple[str, str]:
    if cs.mode:
        return cs.mode, "global"
    return cfg.agy.mode, "config"


def render_status(cs: "ChatState", cfg: "Config") -> str:
    model, model_src = _effective_model(cs, cfg)
    mode, mode_src = _effective_mode(cs, cfg)
    effort = f"思考度:    {cs.codex_effort}\n" if cs.agent == "codex" else ""
    if cs.agent == "codex" and mode == "code" and not cfg.codex_sandbox:
        effort += "⚠️ Codex 沙箱已關閉（主機帳號權限）\n"
    session = "active (resumes next turn)" if cs.session_active else "fresh (next turn starts new)"
    home = os.path.expanduser("~")
    if cs.chat_dir == home:
        workdir = "~"
    elif cs.chat_dir.startswith(home + os.sep):
        workdir = "~" + cs.chat_dir[len(home):]
    else:
        workdir = cs.chat_dir
    return (
        "🟢 Antigravity Bridge — Status\n"
        "All chats:\n"
        f"Agent:      {cs.agent}\n"
        f"Model:      {model}  [{model_src}]\n"
        f"{effort}"
        f"Mode:       {mode}  [{mode_src}]\n"
        "\n"
        "This chat:\n"
        f"  Session:  {session}\n"
        f"  Turns:    {cs.turn_count}\n"
        f"  Workdir:  {workdir}"
    )


def _render_agent_picker(cs: "ChatState") -> BridgeReply:
    buttons = [
        {"text": ("● " if cs.agent == name else "○ ") + name, "callback_data": f"a:{name}"}
        for name in AGENTS
    ]
    return BridgeReply(
        text=f"Choose an agent for all chats\n\nCurrent: {cs.agent}",
        keyboard=[buttons, [{"text": "← Back to settings", "callback_data": "nav:settings"}]],
    )


def _select_agent(cs: "ChatState", choice: str, state: "State | None") -> BridgeReply:
    if choice not in AGENTS:
        return BridgeReply("Usage: /agent agy or /agent codex")
    cs.agent = choice
    if state is not None:
        state.publish_settings(cs)
    return BridgeReply(f"Agent: {choice} (all chats)", toast=f"Agent: {choice}")


def _settings_keyboard() -> InlineKeyboard:
    return [
        [{"text": "Change agent", "callback_data": "nav:agent"}],
        [
            {"text": "🤖 Change model", "callback_data": "nav:model"},
            {"text": "🛡 Change mode", "callback_data": "nav:mode"},
        ],
        [{"text": "🧹 Reset session", "callback_data": "R"}],
        [{"text": "🔄 Refresh", "callback_data": "nav:settings"}],
    ]


def _model_keyboard(current_per_chat: str, choices: tuple[str, ...], prefix: str) -> InlineKeyboard:
    rows: InlineKeyboard = []
    for m in choices:
        cb = f"{prefix}:{m}"
        if len(cb.encode("utf-8")) > 64:
            continue
        marker = "● " if m == current_per_chat else "○ "
        rows.append([{"text": marker + m, "callback_data": cb}])
    default_marker = "● " if not current_per_chat else "○ "
    rows.append([
        {"text": default_marker + "Use default model", "callback_data": f"{prefix}:{_DEFAULT_TOKEN}"}
    ])
    rows.append([{"text": "← Back to settings", "callback_data": "nav:settings"}])
    return rows


def _mode_keyboard(current_per_chat: str) -> InlineKeyboard:
    cells: list[dict[str, object]] = []
    for value, label in MODE_CHOICES:
        marker = "● " if value == current_per_chat else "○ "
        cells.append({"text": marker + label, "callback_data": f"M:{value}"})
    default_marker = "● " if not current_per_chat else "○ "
    return [
        cells,
        [{"text": default_marker + "Use config default", "callback_data": f"M:{_DEFAULT_TOKEN}"}],
        [{"text": "← Back to settings", "callback_data": "nav:settings"}],
    ]


def _render_settings(cs: "ChatState", cfg: "Config") -> BridgeReply:
    return BridgeReply(text=render_status(cs, cfg), keyboard=_settings_keyboard())


def _render_model_picker(cs: "ChatState", cfg: "Config") -> BridgeReply:
    if cs.agent == "codex":
        rows: InlineKeyboard = [
            [{"text": ("● " if level == cs.codex_effort else "○ ") + level,
              "callback_data": f"effort:{level}"}]
            for level in CODEX_EFFORTS
        ]
        rows.append([{"text": "← 返回設定", "callback_data": "nav:settings"}])
        return BridgeReply(
            f"🤖 {CODEX_MODEL}\n選擇所有聊天室的思考度，目前為 {cs.codex_effort}",
            keyboard=rows,
        )
    cur, src = _effective_model(cs, cfg)
    return BridgeReply(
        text=f"🤖 Choose an agy model for all chats\n\nCurrent: {cur}  [{src}]",
        keyboard=_model_keyboard(cs.model, get_model_choices(), "m"),
    )


def _select_effort(cs: "ChatState", level: str, state: "State | None") -> BridgeReply:
    if level not in CODEX_EFFORTS:
        return BridgeReply(f"Codex 僅支援 {CODEX_MODEL}。請用 /model 選擇思考度。")
    cs.codex_effort = level
    if state is not None:
        state.publish_settings(cs)
    return BridgeReply(f"✅ 所有聊天室已設定為 {CODEX_MODEL}，思考度 {level}", toast=level)


def _render_mode_picker(cs: "ChatState", cfg: "Config") -> BridgeReply:
    cur, src = _effective_mode(cs, cfg)
    return BridgeReply(
        text=f"🛡 Choose a mode for all chats\n\nCurrent: {cur}  [{src}]",
        keyboard=_mode_keyboard(cs.mode),
    )


_USAGE_GROUP_ALIASES: dict[str, str] = {
    "gemini models": "Gemini",
    "claude and gpt models": "Claude & GPT",
}
_USAGE_LABEL_ALIASES: dict[str, str] = {
    "weekly limit remaining": "Weekly",
    "five hour limit remaining": "5-Hour",
    "daily limit remaining": "Daily",
    "hourly limit remaining": "Hourly",
}
_USAGE_HEADER_HTML = "📊 <b>Model Quota</b>"


def _normalize_usage_group(group: str) -> str:
    return _USAGE_GROUP_ALIASES.get(group.strip().lower(), group.strip())


def _normalize_usage_label(label: str) -> str:
    cleaned = label.strip()
    alias = _USAGE_LABEL_ALIASES.get(cleaned.lower())
    if alias:
        return alias
    return re.sub(r"\s+limit\s+remaining$", "", cleaned, flags=re.IGNORECASE)


def _usage_bar(pct_raw: str, *, width: int = 10) -> tuple[str, str, str]:
    """Return (status_dot, bar, padded_pct) for a percentage string like '93%'."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*%?\s*$", pct_raw)
    if not m:
        return "⚪", "░" * width, pct_raw.strip()
    pct = max(0.0, min(100.0, float(m.group(1))))
    pct_int = round(pct)
    if pct_int >= 50:
        dot = "🟢"
    elif pct_int >= 20:
        dot = "🟡"
    else:
        dot = "🔴"
    if pct_int >= 100:
        filled = width
    elif pct_int <= 0:
        filled = 0
    else:
        filled = max(1, min(width - 1, round(pct_int / 100 * width)))
    bar = "█" * filled + "░" * (width - filled)
    return dot, bar, f"{pct_int:>3}%"


def _format_reset_countdown(reset_raw: str, *, now: datetime) -> str:
    if not reset_raw:
        return ""
    try:
        dt = datetime.fromisoformat(reset_raw.replace("Z", "+00:00"))
    except ValueError:
        return reset_raw
    if dt.year <= 1970:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta_s = int((dt - now).total_seconds())
    if delta_s <= 0:
        return "now"
    if delta_s < 3600:
        return f"{max(1, delta_s // 60)}m"
    if delta_s < 86400:
        h, m = divmod(delta_s // 60, 60)
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(delta_s // 3600, 24)
    return f"{d}d {h}h" if h else f"{d}d"


def _format_usage_output(raw: str, *, now: datetime | None = None) -> str:
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        return "(no usage data)"
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    groups: dict[str, list[tuple[str, str, str]]] = {}
    extra_lines: list[str] = []
    parsed_any = False

    for line in lines:
        cols = line.split("\t")
        if len(cols) == 4:
            parsed_any = True
            group_raw, label_raw, pct_raw, reset_raw = (c.strip() for c in cols)
            group = _normalize_usage_group(group_raw)
            label = _normalize_usage_label(label_raw)
            groups.setdefault(group, []).append((label, pct_raw, reset_raw))
        else:
            extra_lines.append(line)

    if not parsed_any:
        return raw

    label_width = min(
        max((len(lbl) for rows in groups.values() for lbl, _, _ in rows), default=6),
        10,
    )
    sections: list[str] = [_USAGE_HEADER_HTML]
    for group, rows in groups.items():
        block = [f"<b>{html.escape(group)}</b>"]
        for label, pct_raw, reset_raw in rows:
            dot, bar, pct_disp = _usage_bar(pct_raw)
            countdown = _format_reset_countdown(reset_raw, now=ref_now)
            padded_label = f"{label:<{label_width}}"
            core = html.escape(f"{padded_label} {bar} {pct_disp}")
            row_str = f"{dot} <code>{core}</code>"
            if countdown:
                row_str += f" · <code>{html.escape(countdown)}</code>"
            block.append(row_str)
        sections.append("\n".join(block))

    if extra_lines:
        sections.append("\n".join(html.escape(line) for line in extra_lines))

    updated = ref_now.astimezone().strftime("%H:%M:%S")
    sections.append(f"<i>Updated {updated}</i>")
    return "\n\n".join(sections)


async def _fetch_usage() -> str:
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    resolved = shutil.which(agy_bin) or agy_bin
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            resolved, "-p", "/usage", "--print-timeout", "30s",
            env=build_safe_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=35.0)
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        return "⚠️ /usage timed out."
    except Exception as err:
        return f"⚠️ Failed to fetch usage: {err}"
    out = stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        err_txt = stderr.decode("utf-8", errors="replace").strip()
        return f"⚠️ /usage failed (exit {proc.returncode}){': ' + err_txt if err_txt else ''}"
    return _format_usage_output(out)


async def _codex_usage_reply() -> BridgeReply:
    result = await codex_info("account/rateLimits/read")
    limits = result.get("rateLimits") or (result.get("rateLimitsByLimitId") or {}).get("codex") or {}
    lines = ["📊 Codex — quota remaining"]
    now = datetime.now(timezone.utc)
    for key in ("primary", "secondary"):
        window = limits.get(key) or {}
        used = window.get("usedPercent")
        if not isinstance(used, (int, float)):
            continue
        minutes = window.get("windowDurationMins")
        label = {300: "5 hours", 10080: "Weekly"}.get(minutes, f"{minutes} min" if minutes else key)
        dot, bar, pct = _usage_bar(str(max(0, 100 - used)))
        lines.append(f"{label}  {dot} {bar} {pct}")
        reset = window.get("resetsAt")
        if isinstance(reset, (int, float)) and reset > 0:
            stamp = datetime.fromtimestamp(reset, timezone.utc)
            lines.append(f"Resets in {_format_reset_countdown(stamp.isoformat(), now=now)}")
    if len(lines) == 1:
        return BridgeReply("⚠️ Codex quota unavailable. Check Codex login and account limits.")
    return BridgeReply("\n".join(lines))


async def render_usage_reply() -> BridgeReply:
    """Fetch quota usage and return a formatted BridgeReply."""
    text = await _fetch_usage()
    parse_mode = "HTML" if text.startswith(_USAGE_HEADER_HTML) else None
    return BridgeReply(
        text=text,
        parse_mode=parse_mode,
    )


_ADMIN_ONLY_REPLY = "🔒 This command is restricted to bot admins."


def _is_group_admin_blocked(msg: "InboundMessage", cfg: "Config") -> bool:
    chat_type = getattr(msg, "chat_type", "private")
    if not is_group_chat(chat_type, msg.chat_id):
        return False
    return not is_authorized_user(msg.user_id, cfg.telegram)


async def handle_text_command(
    msg: "InboundMessage",
    cs: "ChatState",
    cfg: "Config",
    *,
    queue: Any | None = None,
    state: "State | None" = None,
) -> BridgeReply | None:
    """Return a reply for a slash command, else None (forward to the selected agent)."""
    stripped = msg.text.strip()
    if not stripped:
        return None
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower().split("@", 1)[0]
    args = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/usage", "/usege"):
        if cs.agent == "codex":
            return await _codex_usage_reply()
        return await render_usage_reply()

    if cmd == "/start":
        return BridgeReply(WELCOME_TEXT)
    if cmd == "/help":
        return BridgeReply(HELP_TEXT)
    if cmd == "/id":
        return BridgeReply(f"🆔 Chat ID: {msg.chat_id}\n👤 User ID: {msg.user_id}")
    if cmd in ("/status", "/info"):
        return BridgeReply(render_status(cs, cfg))
    if cmd == "/thinking" and cs.agent == "codex":
        cmd = "/model"
    if cmd in ("/settings", "/agent", "/model", "/mode") and msg.user_id not in cfg.telegram.settings_admins:
        return BridgeReply(_ADMIN_ONLY_REPLY)
    if cmd == "/settings":
        return _render_settings(cs, cfg)
    if cmd == "/agent":
        return _select_agent(cs, args.lower(), state) if args else _render_agent_picker(cs)
    if cmd == "/model":
        if cs.agent == "codex":
            level = args.lower().removeprefix(CODEX_MODEL + " ").strip()
            if not level or level == CODEX_MODEL:
                return _render_model_picker(cs, cfg)
            return _select_effort(cs, DEFAULT_CODEX_EFFORT if level == "default" else level, state)
        if args:
            if not is_valid_model(args):
                return BridgeReply(f"⚠️ Unsupported model: {args}")
            cs.model = args
            if state is not None:
                state.publish_settings(cs)
            return BridgeReply(f"🤖 Model set to {args} for all chats")
        return _render_model_picker(cs, cfg)
    if cmd == "/mode":
        if args:
            mode_val = args.lower()
            if mode_val in {"code", "plan"}:
                cs.mode = mode_val
                if state is not None:
                    state.publish_settings(cs)
                return BridgeReply(f"🛡 Mode set to {mode_val} for all chats")
            return BridgeReply(f"⚠️ Unsupported mode: {args}")
        return _render_mode_picker(cs, cfg)
    if cmd == "/reset":
        if _is_group_admin_blocked(msg, cfg):
            return BridgeReply(_ADMIN_ONLY_REPLY)
        cs.reset_session()
        return BridgeReply("🧹 Session reset. The next message starts fresh.")
    if cmd == "/thinking":
        mode = args.lower()
        if mode in ("on", "true", "1"):
            return BridgeReply("💭 Thinking visibility is not available in agy bridge mode.")
        if mode in ("off", "false", "0"):
            return BridgeReply("💭 agy bridge mode already suppresses thinking streams.")
        return BridgeReply("💭 agy bridge mode does not expose thinking streams.")
    if cmd == "/compact":
        if cfg.agy.auto_compact:
            return BridgeReply(
                f"🗜️ Manual /compact is not exposed; auto-compact threshold is set to {cfg.agy.auto_compact}."
            )
        return BridgeReply("🗜️ Manual /compact is not supported; configure agy.auto_compact in config.json.")
    if cmd == "/image":
        mode = args.lower()
        if mode in ("on", "true", "1"):
            if _is_group_admin_blocked(msg, cfg):
                return BridgeReply(_ADMIN_ONLY_REPLY)
            cs.photo_enabled = True
            return BridgeReply("📸 Photo processing: ON")
        if mode in ("off", "false", "0"):
            if _is_group_admin_blocked(msg, cfg):
                return BridgeReply(_ADMIN_ONLY_REPLY)
            cs.photo_enabled = False
            return BridgeReply("📸 Photo processing: OFF")
        state_lbl = "ON" if cs.photo_enabled else "OFF"
        return BridgeReply(f"📸 Photo processing is currently {state_lbl}. Use /image on or /image off.")
    if cmd == "/files":
        if args.lower() == "clean":
            if _is_group_admin_blocked(msg, cfg):
                return BridgeReply(_ADMIN_ONLY_REPLY)
            removed = clean_inbox(cs.chat_dir, max_age_hours=0)
            return BridgeReply(f"🧹 Inbox cleaned: {removed} files removed")
        files = list_inbox(cs.chat_dir, limit=20)
        if not files:
            return BridgeReply("📭 Inbox is empty")
        return BridgeReply("📎 Inbox:\n" + "\n".join(f"• {f}" for f in files))
    if cmd == "/queue":
        if queue is not None and hasattr(queue, "status"):
            sig = inspect.signature(queue.status)
            if "chat_id" in sig.parameters:
                lines = queue.status(chat_id=msg.chat_id)
            else:
                lines = queue.status()
            return BridgeReply("📋 Queue status:\n" + "\n".join(lines))
        return BridgeReply("📋 Queue status is not available.")
    return None


async def handle_callback(
    cq: "CallbackQuery",
    cs: "ChatState",
    cfg: "Config",
    *, state: "State | None" = None,
) -> BridgeReply:
    """Handle inline-keyboard button taps. Always returns a reply to render."""
    data = cq.data
    if cq.user_id not in cfg.telegram.settings_admins:
        return BridgeReply(_ADMIN_ONLY_REPLY, toast="Admin only")

    if data == "nav:status":
        return BridgeReply(render_status(cs, cfg))
    if data == "nav:settings":
        return _render_settings(cs, cfg)
    if data == "nav:agent":
        return _render_agent_picker(cs)
    if data.startswith("a:"):
        return _select_agent(cs, data[2:], state)
    if data == "nav:model":
        return _render_model_picker(cs, cfg)
    if data == "nav:mode":
        return _render_mode_picker(cs, cfg)
    if data == "R":
        cs.reset_session()
        rep = _render_settings(cs, cfg)
        return BridgeReply(text=rep.text, keyboard=rep.keyboard, toast="Session reset")

    if data.startswith("effort:") and cs.agent == "codex":
        return _select_effort(cs, data.removeprefix("effort:"), state)
    if data.startswith("c:") and cs.agent == "codex":
        # Old Codex model buttons can only open the new picker.
        return _render_model_picker(cs, cfg)
    if data.startswith("m:") and cs.agent == "agy":
        choice = data[2:]
        if choice == _DEFAULT_TOKEN:
            choice = ""
        elif choice not in get_model_choices():
            return BridgeReply("⚠️ Model unavailable. Try /model again.")
        cs.model = choice
        if state is not None:
            state.publish_settings(cs)
        toast = f"Model: {choice}" if choice else "Using config default"
        rep = _render_settings(cs, cfg)
        return BridgeReply(text=rep.text, keyboard=rep.keyboard, toast=toast)

    if data.startswith("M:"):
        choice = data[2:]
        valid_modes = {v for v, _ in MODE_CHOICES}
        if choice == _DEFAULT_TOKEN:
            cs.mode = ""
            toast = "Using config default"
        elif choice in valid_modes:
            cs.mode = choice
            toast = f"Mode: {choice}"
        else:
            toast = "Unknown choice"
        if state is not None:
            state.publish_settings(cs)
        rep = _render_settings(cs, cfg)
        return BridgeReply(text=rep.text, keyboard=rep.keyboard, toast=toast)

    return _render_settings(cs, cfg)
