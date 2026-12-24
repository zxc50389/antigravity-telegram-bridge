"""Long-running daemon: poll Telegram, route through agy, reply."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, is_dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from src.agy_runner import WORKER_POOL, AgyResult, StreamEvent, build_safe_env
from src.codex_runner import CODEX_WORKER_POOL
from src.commands import (
    BOT_COMMANDS,
    handle_callback,
    handle_text_command,
    refresh_model_choices,
)
from src.config import Config, load_config
from src.health import (
    configure_memory_limit,
    memory_healthy,
    record_error,
    record_turn,
    register_child_pids_provider,
    start_server,
)
from src.media import (
    archive_pending_outbox,
    build_media_prompt,
    clean_inbox,
    clean_outbox,
    dispatch_outbox_images,
)
from src.okf_memory import attach_memory
from src.queue import TurnQueue
from src.state import ChatState, State, load_state, save_state
from src.telegram import (
    CallbackQuery,
    InboundMessage,
    TelegramClient,
    chunk_message,
    is_authorized,
    is_authorized_user,
    is_bot_addressed,
    is_group_chat,
    strip_bot_mention,
)
from src.turn import EMPTY_PROMPT_EXIT_CODE, execute_agy
from src.webhook import drain_webhook_updates, start_webhook_server

LOG = logging.getLogger("antigravity_telegram_bridge")
DEFAULT_CONFIG_PATH = Path(__file__).parent.parent / "config.json"
DEFAULT_STATE_PATH = Path.home() / ".antigravity" / "bridge" / "state.json"
DEFAULT_CHATS_ROOT = Path.home() / ".antigravity" / "bridge" / "chats"
DEFAULT_AGY_BIN = "agy"
LONG_POLL_TIMEOUT = 30
AGY_TIMEOUT_S = 900.0
_QUEUE = TurnQueue()


class _TelegramLike(Protocol):
    async def __aenter__(self) -> "_TelegramLike": ...
    async def __aexit__(self, *exc: object) -> None: ...
    async def get_me(self) -> dict[str, Any]: ...
    async def get_updates(self, offset: int, timeout: int = 30) -> list[dict[str, Any]]: ...
    async def send_message(
        self, chat_id: int, text: str, *, keyboard: Any | None = None, parse_mode: str | None = None
    ) -> int | None: ...
    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Any | None = None, parse_mode: str | None = None
    ) -> None: ...
    async def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None: ...
    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None: ...


RunAgyFunc = Callable[..., Awaitable[AgyResult]]


@dataclass(frozen=True)
class DaemonInfo:
    bot_username: str
    started_at: float
    agy_version: str
    bot_id: int | None = None


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


async def _send_reply(
    tg: _TelegramLike,
    chat_id: int,
    text: str,
    *,
    keyboard: Any | None = None,
    parse_mode: str | None = None,
    reply_to_message_id: int | None = None,
) -> int | None:
    kwargs: dict[str, Any] = {}
    if keyboard is not None:
        kwargs["keyboard"] = keyboard
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    if reply_to_message_id is not None and _accepts_kwarg(tg.send_message, "reply_to_message_id"):
        kwargs["reply_to_message_id"] = reply_to_message_id
    return await tg.send_message(chat_id, text, **kwargs)


def _group_reply_id(msg: InboundMessage) -> int | None:
    if is_group_chat(msg.chat_type, msg.chat_id) and msg.message_id is not None:
        return msg.message_id
    return None


def _resolve_agy_path() -> str:
    return os.environ.get("AGY_BIN") or DEFAULT_AGY_BIN


def _resolve_chats_root(cfg: Config) -> Path:
    if cfg.agy.chats_root:
        return Path(cfg.agy.chats_root).expanduser()
    return DEFAULT_CHATS_ROOT


def _bridge_version() -> str:
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip() or "0.2.2"
    except Exception:
        return "0.2.2"


def _detect_agy_version(agy_path: str) -> str:
    try:
        out = subprocess.run(
            [agy_path, "--version"],
            env=build_safe_env(),
            capture_output=True, text=True, check=False, timeout=10,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception as err:
        LOG.warning("agy --version failed: %s", err)
    return "unknown"


def _ensure_chat_state(state: State, chat_id: int, chats_root: Path) -> ChatState:
    cs = state.chats.get(chat_id)
    if cs is not None:
        Path(cs.chat_dir).mkdir(parents=True, exist_ok=True)
        return cs
    chat_dir = chats_root / str(chat_id)
    chat_dir.mkdir(parents=True, exist_ok=True)
    cs = ChatState(chat_dir=str(chat_dir))
    state.settings.apply(cs)
    state.chats[chat_id] = cs
    return cs


def _format_timeout_reply(agent: str = "agy") -> str:
    minutes = AGY_TIMEOUT_S / 60
    return (
        f"⏱️ {agent} turn cut off at {minutes:.0f} min.\n\n"
        "• Send a shorter follow-up\n"
        "• Split into smaller steps\n"
        "• /reset to start fresh"
    )


_TOOL_LABELS: dict[str, str] = {
    "view_file": "Reading file",
    "read_file": "Reading file",
    "run_command": "Running command",
    "grep_search": "Searching files",
    "find_by_name": "Finding files",
    "list_dir": "Listing directory",
    "search_web": "Searching web",
    "read_url_content": "Reading webpage",
    "write_to_file": "Writing file",
    "write_file": "Writing file",
    "replace_file_content": "Editing file",
    "edit_file": "Editing file",
    "image_generation": "Generating image",
    "invoke_subagent": "Running subagent",
}
_STREAM_EDIT_INTERVAL_S = 1.2
_STREAM_PREVIEW_LIMIT = 3900


class _TelegramStreamer:
    """Streams live tool/text progress into one Telegram message via throttled edits."""

    def __init__(
        self,
        tg: _TelegramLike,
        chat_id: int,
        *,
        reply_to_message_id: int | None = None,
    ) -> None:
        self._tg = tg
        self._chat_id = chat_id
        self._reply_to_message_id = reply_to_message_id
        self._msg_id: int | None = None
        self._last_edit: float = 0.0
        self._last_rendered: str = ""
        self._has_text: bool = False

    async def start(self) -> None:
        try:
            self._msg_id = await _send_reply(
                self._tg,
                self._chat_id,
                "💭 Thinking…",
                reply_to_message_id=self._reply_to_message_id,
            )
            self._last_rendered = "💭 Thinking…"
            self._last_edit = time.monotonic()
        except Exception:
            self._msg_id = None

    async def _maybe_edit(self, text: str, *, force: bool = False) -> None:
        if self._msg_id is None or text == self._last_rendered:
            return
        now = time.monotonic()
        if not force and (now - self._last_edit) < _STREAM_EDIT_INTERVAL_S:
            return
        try:
            await self._tg.edit_message_text(self._chat_id, self._msg_id, text)
            self._last_rendered = text
            self._last_edit = now
        except Exception:
            pass

    async def on_event(self, ev: StreamEvent) -> None:
        if ev.kind == "tool" and not self._has_text:
            label = _TOOL_LABELS.get(ev.tool_name, f"Running {ev.tool_name}")
            await self._maybe_edit(f"🔧 {label}…")
        elif ev.kind == "text" and ev.text and ev.text.strip():
            self._has_text = True
            preview = ev.text
            if len(preview) > _STREAM_PREVIEW_LIMIT:
                preview = preview[:_STREAM_PREVIEW_LIMIT] + "\n…"
            await self._maybe_edit(preview + " ▍")

    async def finalize(self, reply: str) -> None:
        if not reply or not reply.strip():
            reply = "(empty reply)"
        chunks = chunk_message(reply)
        if not chunks:
            return
        start_idx = 0
        if self._msg_id is not None:
            try:
                await self._tg.edit_message_text(self._chat_id, self._msg_id, chunks[0])
                start_idx = 1
            except Exception as err:
                LOG.warning("stream finalize edit failed (sending fresh): %s", err)
        for i, chunk in enumerate(chunks[start_idx:]):
            reply_id = self._reply_to_message_id if (start_idx == 0 and i == 0) else None
            await _send_reply(self._tg, self._chat_id, chunk, reply_to_message_id=reply_id)


async def _do_turn(
    msg: InboundMessage, tg: _TelegramLike, cs: ChatState,
    cfg: Config, agy_path: str,
    *, state: State | None = None, info: DaemonInfo | None = None,
) -> None:
    reply_to_id = _group_reply_id(msg)
    prompt = await build_media_prompt(msg, tg, cs, cfg)
    if prompt is None:
        return
    if not prompt.strip():
        try:
            await _send_reply(
                tg,
                msg.chat_id,
                "⚠️ Empty prompt. Please provide text or a supported attachment.",
                reply_to_message_id=reply_to_id,
            )
        except Exception as err:
            LOG.error("sendMessage failed chat=%s: %s", msg.chat_id, err)
        return
    if is_group_chat(msg.chat_type, msg.chat_id) and getattr(msg, "sender_name", ""):
        prompt = f"[{msg.sender_name}] {prompt}"
    if is_dataclass(msg) and hasattr(msg, "text"):
        msg = replace(msg, text=prompt)
    try:
        await tg.send_chat_action(msg.chat_id, "typing")
    except Exception:
        pass

    # Clear any leftover pending outbox images from prior failed/aborted turns
    # so only images produced during this turn can be dispatched.
    try:
        stale_outbox = archive_pending_outbox(cs.chat_dir)
        if stale_outbox:
            LOG.warning("archived %d stale outbox image(s) before turn chat=%s", stale_outbox, msg.chat_id)
    except Exception:
        pass

    agent = cs.agent
    streamer: _TelegramStreamer | None = None
    if cfg.agy.stream_mode:
        streamer = _TelegramStreamer(tg, msg.chat_id, reply_to_message_id=reply_to_id)
        await streamer.start()
        text, code = await execute_agy(
            tg, msg.chat_id, msg, cs, cfg, agy_path, on_event=streamer.on_event,
        )
    else:
        text, code = await execute_agy(tg, msg.chat_id, msg, cs, cfg, agy_path)

    if code == EMPTY_PROMPT_EXIT_CODE:
        reply = text or "⚠️ Empty prompt. Please provide text or a supported attachment."
    elif code == 124:
        record_error()
        reply = _format_timeout_reply(agent)
    elif code != 0:
        record_error()
        err_detail = f"\n\n{text}" if text and text.strip() else ""
        reply = f"⚠️ {agent} error (exit {code}){err_detail}"
    else:
        record_turn()
        if agent == "agy":
            cs.has_session = True
        cs.turn_count += 1
        reply = text if (text and text.strip()) else "(empty reply)"
    # Post-turn maintenance: update OKF memory layer, clean inbox
    try:
        attach_memory(
            cs.chat_dir,
            state,
            bridge_version=_bridge_version(),
            bot_username=info.bot_username if info else "",
            memory_limit_bytes=cfg.safety.memory.limit_bytes,
            chat_id=msg.chat_id,
            cfg=cfg,
        )
        clean_inbox(cs.chat_dir, max_age_hours=cfg.safety.inbox.max_age_hours)
        clean_outbox(cs.chat_dir, max_age_hours=cfg.safety.inbox.max_age_hours)
    except Exception:
        pass
    try:
        if streamer is not None:
            await streamer.finalize(reply)
        else:
            await _send_reply(tg, msg.chat_id, reply, reply_to_message_id=reply_to_id)
    except Exception as err:
        LOG.error("sendMessage failed chat=%s: %s", msg.chat_id, err)
    if code == 0:
        try:
            sent_images = await dispatch_outbox_images(
                tg, msg.chat_id, cs.chat_dir, reply_to_message_id=reply_to_id
            )
            if sent_images:
                LOG.info("dispatched %d outbox image(s) chat=%s", len(sent_images), msg.chat_id)
        except Exception as err:
            LOG.error("outbox dispatch failed chat=%s: %s", msg.chat_id, err)
    else:
        try:
            archive_pending_outbox(cs.chat_dir)
        except Exception:
            pass


async def _process_text(
    msg: InboundMessage, tg: _TelegramLike, state: State,
    state_path: Path, chats_root: Path, cfg: Config,
    agy_path: str, info: DaemonInfo,
    *, start_turn_worker: Callable[[InboundMessage], None] | None = None,
) -> None:
    if (
        cfg.telegram.group_require_mention
        and is_group_chat(msg.chat_type, msg.chat_id)
        and not is_bot_addressed(msg, bot_username=info.bot_username, bot_id=info.bot_id)
    ):
        return
    if not is_authorized(msg, cfg.telegram):
        LOG.info("drop unauth user=%s chat=%s", msg.user_id, msg.chat_id)
        return

    if is_group_chat(msg.chat_type, msg.chat_id) and msg.text and is_dataclass(msg):
        cleaned = strip_bot_mention(msg.text, info.bot_username)
        if cleaned != msg.text:
            msg = replace(msg, text=cleaned)

    cs = _ensure_chat_state(state, msg.chat_id, chats_root)
    save_state(state_path, state)

    reply_to_id = _group_reply_id(msg)
    had_session = cs.has_session
    had_codex_thread = bool(cs.codex_thread)
    first_tok = msg.text.strip().split(maxsplit=1)[0].lower().split("@", 1)[0] if msg.text.strip() else ""
    if first_tok in ("/usage", "/usege"):
        try:
            await tg.send_chat_action(msg.chat_id, "typing")
        except Exception:
            pass
    reply = await handle_text_command(
        msg, cs, cfg, queue=_QUEUE, state=state,
    )
    if reply is not None:
        if had_session and not cs.has_session:
            await WORKER_POOL.invalidate(cs.chat_dir)
        if had_codex_thread and not cs.codex_thread:
            await CODEX_WORKER_POOL.invalidate(cs.chat_dir)
        save_state(state_path, state)
        try:
            await _send_reply(
                tg,
                msg.chat_id,
                reply.text,
                keyboard=reply.keyboard,
                parse_mode=reply.parse_mode,
                reply_to_message_id=reply_to_id,
            )
        except Exception as err:
            LOG.error("sendMessage failed chat=%s: %s", msg.chat_id, err)
        return

    status = await _QUEUE.submit(msg)
    if status is not None:
        try:
            await _send_reply(tg, msg.chat_id, status, reply_to_message_id=reply_to_id)
        except Exception as err:
            LOG.error("sendMessage queue status failed chat=%s: %s", msg.chat_id, err)
        return

    if start_turn_worker is not None:
        start_turn_worker(msg)
        return

    # Direct fallback if _process_text is invoked standalone in unit tests
    current: InboundMessage | None = msg
    current_fut: asyncio.Future[str | None] | None = None
    while current is not None:
        try:
            cur_cs = _ensure_chat_state(state, current.chat_id, chats_root)
            await _do_turn(current, tg, cur_cs, cfg, agy_path, state=state, info=info)
        finally:
            if current_fut is not None and not current_fut.done():
                current_fut.set_result(None)
            save_state(state_path, state)
            next_item = _QUEUE.next()
            if next_item is not None:
                current, current_fut = next_item
            else:
                _QUEUE.complete()
                current = None
                current_fut = None


async def _process_callback(
    cq: CallbackQuery, tg: _TelegramLike, state: State,
    state_path: Path, chats_root: Path, cfg: Config, info: DaemonInfo,
) -> None:
    if not is_authorized(
        InboundMessage(
            update_id=cq.update_id,
            chat_id=cq.chat_id,
            user_id=cq.user_id,
            text="",
            chat_type=cq.chat_type,
        ),
        cfg.telegram,
    ):
        LOG.info("drop unauth callback user=%s", cq.user_id)
        try:
            await tg.answer_callback_query(cq.callback_query_id, text="Not authorized")
        except Exception:
            pass
        return

    if cq.user_id not in cfg.telegram.settings_admins:
        LOG.info("drop non-admin settings callback user=%s chat=%s", cq.user_id, cq.chat_id)
        try:
            await tg.answer_callback_query(cq.callback_query_id, text="Admin only")
        except Exception:
            pass
        return

    cs = _ensure_chat_state(state, cq.chat_id, chats_root)
    had_session = cs.has_session
    had_codex_thread = bool(cs.codex_thread)
    reply = await handle_callback(cq, cs, cfg, state=state)
    if had_session and not cs.has_session:
        await WORKER_POOL.invalidate(cs.chat_dir)
    if had_codex_thread and not cs.codex_thread:
        await CODEX_WORKER_POOL.invalidate(cs.chat_dir)
    save_state(state_path, state)

    try:
        await tg.answer_callback_query(cq.callback_query_id, text=reply.toast)
    except Exception:
        pass
    try:
        if reply.parse_mode:
            await tg.edit_message_text(
                cq.chat_id, cq.message_id, reply.text,
                keyboard=reply.keyboard, parse_mode=reply.parse_mode,
            )
        else:
            await tg.edit_message_text(
                cq.chat_id, cq.message_id, reply.text, keyboard=reply.keyboard
            )
    except Exception as err:
        LOG.warning("editMessageText failed (sending fresh): %s", err)
        try:
            if reply.parse_mode:
                await tg.send_message(
                    cq.chat_id, reply.text,
                    keyboard=reply.keyboard, parse_mode=reply.parse_mode,
                )
            else:
                await tg.send_message(cq.chat_id, reply.text, keyboard=reply.keyboard)
        except Exception as err2:
            LOG.error("fallback sendMessage failed: %s", err2)


async def _fetch_updates(tg: _TelegramLike, offset: int) -> list[dict[str, Any]]:
    try:
        return await asyncio.wait_for(
            tg.get_updates(offset=offset, timeout=LONG_POLL_TIMEOUT),
            timeout=LONG_POLL_TIMEOUT + 5,
        )
    except asyncio.TimeoutError:
        return []
    except Exception as err:
        LOG.warning("getUpdates failed: %s", err)
        await asyncio.sleep(2)
        return []


async def run(
    *, cfg: Config, state_path: Path, chats_root: Path,
    tg: _TelegramLike, agy_path: str, info: DaemonInfo,
    stop_event: asyncio.Event,
    webhook_url: str = "", webhook_secret: str = "",
) -> int:
    _QUEUE.reset(
        owner_chat_id=cfg.telegram.allowed_user_ids[0] if cfg.telegram.allowed_user_ids else 0,
        owner_user_id=cfg.telegram.allowed_user_ids[0] if cfg.telegram.allowed_user_ids else 0,
        max_depth=cfg.safety.queue.max_depth,
        max_per_user=cfg.safety.queue.max_per_user,
        cooldown_seconds=cfg.safety.queue.cooldown_seconds,
    )
    configure_memory_limit(cfg.safety.memory.limit_bytes)
    register_child_pids_provider(lambda: WORKER_POOL.child_pids() + CODEX_WORKER_POOL.child_pids())
    mem_check_interval = max(1, cfg.safety.memory.check_interval_loops)
    chats_root.mkdir(parents=True, exist_ok=True)
    state = load_state(state_path, chats_root, admin_ids=cfg.telegram.settings_admins)
    if state.chats:
        save_state(state_path, state)  # Persist global settings before the first update.
    tick = 0
    exit_code = 0
    turn_task: asyncio.Task[None] | None = None
    active_info = info
    last_identity_retry = 0.0

    async def _maybe_resolve_bot_identity() -> None:
        nonlocal active_info, last_identity_retry
        if active_info.bot_username not in ("", "?"):
            return
        if not hasattr(tg, "get_me"):
            return
        now = time.monotonic()
        if last_identity_retry and (now - last_identity_retry) < 30.0:
            return
        last_identity_retry = now
        try:
            me = await tg.get_me()
            uname = me.get("username")
            raw_id = me.get("id")
            bot_uname = f"@{uname}" if isinstance(uname, str) and uname else active_info.bot_username
            bot_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else active_info.bot_id
            if bot_uname != active_info.bot_username or bot_id != active_info.bot_id:
                active_info = replace(active_info, bot_username=bot_uname, bot_id=bot_id)
                LOG.info("resolved bot identity on retry: bot=%s id=%s", bot_uname, bot_id)
        except Exception as err:
            LOG.warning("retry getMe failed: %s", err)

    async def _run_turn_queue(first_msg: InboundMessage) -> None:
        current: InboundMessage | None = first_msg
        current_fut: asyncio.Future[str | None] | None = None
        while current is not None:
            try:
                cur_cs = _ensure_chat_state(state, current.chat_id, chats_root)
                await _do_turn(current, tg, cur_cs, cfg, agy_path, state=state, info=active_info)
            except Exception:
                LOG.exception("turn execution failed chat=%s", current.chat_id)
            finally:
                if current_fut is not None and not current_fut.done():
                    current_fut.set_result(None)
                try:
                    save_state(state_path, state)
                except Exception:
                    LOG.exception("save_state failed after turn")
                next_item = _QUEUE.next()
                if next_item is not None:
                    current, current_fut = next_item
                else:
                    _QUEUE.complete()
                    current = None
                    current_fut = None

    def _start_turn_worker(first_msg: InboundMessage) -> None:
        nonlocal turn_task
        turn_task = asyncio.create_task(_run_turn_queue(first_msg))

    async with tg:
        if webhook_url and hasattr(tg, "set_webhook"):
            try:
                wh_res = await tg.set_webhook(webhook_url, webhook_secret)  # type: ignore[attr-defined]
                if wh_res.get("ok"):
                    LOG.info("webhook setup: %s", wh_res.get("description") or "ok")
                else:
                    LOG.error("webhook setup failed: %s", wh_res)
            except Exception as err:
                LOG.error("webhook setup raised: %s", err)
        try:
            while not stop_event.is_set():
                tick += 1
                # Periodic maintenance: reap idle workers and enforce memory health gate.
                if tick % mem_check_interval == 0:
                    try:
                        await WORKER_POOL.reap_idle()
                        await CODEX_WORKER_POOL.reap_idle()
                    except Exception:
                        LOG.exception("reap_idle failed")
                    if not memory_healthy(cfg.safety.memory.limit_bytes):
                        evicted = 0
                        while not memory_healthy(cfg.safety.memory.limit_bytes):
                            evicted_any = await WORKER_POOL.evict_one_idle()
                            if not evicted_any:
                                evicted_any = await CODEX_WORKER_POOL.evict_one_idle()
                            if not evicted_any:
                                break
                            evicted += 1
                        if evicted:
                            LOG.warning(
                                "evicted %d idle worker(s) to stay within memory limit",
                                evicted,
                            )
                    if not memory_healthy(cfg.safety.memory.limit_bytes):
                        LOG.critical("memory limit exceeded — triggering self-restart (exit 1)")
                        exit_code = 1
                        stop_event.set()
                        break

                if webhook_url:
                    updates = drain_webhook_updates()
                else:
                    updates = await _fetch_updates(tg, state.last_update_id + 1)
                    updates.extend(drain_webhook_updates())
                for upd in updates:
                    try:
                        uid_raw = upd.get("update_id", 0)
                        if isinstance(uid_raw, int) and not isinstance(uid_raw, bool):
                            state.last_update_id = max(state.last_update_id, uid_raw)

                        msg = parse_update_for_daemon(upd)
                        if msg is not None:
                            if is_group_chat(msg.chat_type, msg.chat_id):
                                await _maybe_resolve_bot_identity()
                            if (
                                cfg.telegram.group_require_mention
                                and is_group_chat(msg.chat_type, msg.chat_id)
                                and not is_bot_addressed(
                                    msg, bot_username=active_info.bot_username, bot_id=active_info.bot_id
                                )
                            ):
                                continue
                            if not is_authorized(msg, cfg.telegram):
                                LOG.info("drop unauth user=%s chat=%s", msg.user_id, msg.chat_id)
                                continue
                            allowed, wait = _QUEUE.check_ratelimit(msg.user_id)
                            if not allowed:
                                try:
                                    await tg.send_message(msg.chat_id, f"⏳ Rate limit. Wait {wait}s.")
                                except Exception as err:
                                    LOG.warning("sendMessage rate-limit notice failed: %s", err)
                                continue
                            await _process_text(
                                msg, tg, state, state_path, chats_root,
                                cfg, agy_path, active_info,
                                start_turn_worker=_start_turn_worker,
                            )
                            continue

                        cq = parse_callback_for_daemon(upd)
                        if cq is not None:
                            await _process_callback(
                                cq, tg, state, state_path, chats_root, cfg, active_info,
                            )
                            continue
                    except Exception:
                        LOG.exception("unhandled error processing update=%s", upd.get("update_id"))

                if not updates:
                    await asyncio.sleep(0.1 if webhook_url else 0)
                save_state(state_path, state)
        finally:
            if turn_task is not None and not turn_task.done():
                try:
                    await turn_task
                except Exception:
                    LOG.exception("in-flight turn task failed during shutdown")
            try:
                save_state(state_path, state)
            except Exception:
                LOG.exception("final save_state failed")
            await WORKER_POOL.close_all()
            await CODEX_WORKER_POOL.close_all()
            if exit_code == 0 and webhook_url and hasattr(tg, "delete_webhook"):
                try:
                    await tg.delete_webhook()  # type: ignore[attr-defined]
                except Exception:
                    pass
    return exit_code


# Aliases to avoid name collisions in the loop above
from src.telegram import parse_callback_query as parse_callback_for_daemon
from src.telegram import parse_update as parse_update_for_daemon


async def _detect_bot_identity(cfg: Config) -> tuple[str, int | None]:
    try:
        async with TelegramClient(cfg.telegram.bot_token) as tg:
            me = await tg.get_me()
            uname = me.get("username")
            raw_id = me.get("id")
            bot_uname = f"@{uname}" if isinstance(uname, str) and uname else "?"
            bot_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
            return bot_uname, bot_id
    except Exception as err:
        LOG.warning("getMe failed: %s", err)
    return "?", None


async def _detect_bot_username(cfg: Config) -> str:
    uname, _ = await _detect_bot_identity(cfg)
    return uname


async def _register_bot_commands(cfg: Config) -> None:
    cmds = list(BOT_COMMANDS)
    try:
        async with TelegramClient(cfg.telegram.bot_token) as tg:
            await tg.set_my_commands(cmds)
            await tg.set_my_commands(cmds, scope={"type": "all_private_chats"})
            await tg.set_my_commands(cmds, scope={"type": "all_group_chats"})
    except Exception as err:
        LOG.warning("setMyCommands failed: %s", err)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    cfg_path = Path(os.environ.get("AGY_BRIDGE_CONFIG") or DEFAULT_CONFIG_PATH)
    state_path = Path(os.environ.get("AGY_BRIDGE_STATE") or DEFAULT_STATE_PATH)
    cfg = load_config(cfg_path)
    chats_root = _resolve_chats_root(cfg)
    agy_path = _resolve_agy_path()
    stop = asyncio.Event()

    async def _go() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)

        health_srv = await start_server()

        wh_task: asyncio.Task | None = None
        wh_secret = ""
        wh_url = os.environ.get("CTI_WEBHOOK_URL", "")
        wh_port = int(os.environ.get("CTI_WEBHOOK_PORT") or "8080")

        tg = TelegramClient(cfg.telegram.bot_token)
        try:
            bot_username, bot_id = await _detect_bot_identity(cfg)
            await _register_bot_commands(cfg)
            models = refresh_model_choices(agy_path, cfg.agy.model_prefixes)
            info = DaemonInfo(
                bot_username=bot_username,
                started_at=time.time(),
                agy_version=_detect_agy_version(agy_path),
                bot_id=bot_id,
            )
            LOG.info(
                "bridge starting bot=%s agy=%s chats_root=%s mode=%s model=%s stream=%s auto_compact=%s system_prompt=%s group_mention=%s group_all_members=%s models=%d",
                info.bot_username, info.agy_version, chats_root,
                cfg.agy.mode, cfg.agy.model or "(default)",
                cfg.agy.stream_mode, cfg.agy.auto_compact or "(default)",
                "yes" if cfg.agy.system_prompt else "no",
                cfg.telegram.group_require_mention,
                cfg.telegram.group_allow_all_members,
                len(models),
            )

            if wh_url:
                wh_secret = (
                    os.environ.get("CTI_WEBHOOK_SECRET")
                    or hashlib.sha256(cfg.telegram.bot_token.encode()).hexdigest()[:32]
                )
                wh_task = asyncio.create_task(start_webhook_server(wh_port, tg, wh_secret))

            exit_code = await run(
                cfg=cfg, state_path=state_path, chats_root=chats_root,
                tg=tg, agy_path=agy_path, info=info, stop_event=stop,
                webhook_url=wh_url, webhook_secret=wh_secret,
            )
            return exit_code
        finally:
            if wh_task is not None:
                wh_task.cancel()
                try:
                    await wh_task
                except Exception:
                    pass
            health_srv.close()
            await health_srv.wait_closed()

    code = asyncio.run(_go())
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
