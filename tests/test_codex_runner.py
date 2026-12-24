import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.agy_runner import StreamEvent
from src.codex_runner import (
    CODEX_WORKER_POOL,
    extract_local_images,
    sanitize_codex_system_prompt,
    sync_codex_instructions,
)
from src.config import AgyConfig, Config, TelegramConfig
from src.state import ChatState
from src.telegram import InboundMessage
from src.turn import execute_agy


_FAKE_APP_SERVER = """#!/usr/bin/env python3
import json, sys
from pathlib import Path

log_path = Path("rpc_log.jsonl")

def log(obj):
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log(msg)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        emit({"id": req_id, "result": {"userAgent": "fake-codex"}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        tid = "aaaaaaaa-1111-2222-3333-444444444444"
        emit({"id": req_id, "result": {"thread": {"id": tid}}})
    elif method == "thread/resume":
        tid = params["threadId"]
        emit({"id": req_id, "result": {"thread": {"id": tid}}})
    elif method == "turn/start":
        tid = params["threadId"]
        inputs = params.get("input") or []
        text_in = next((i["text"] for i in inputs if i.get("type") == "text"), "")
        emit({"id": req_id, "result": {"turn": {"id": "turn-1"}}})
        if text_in == "__FAIL__":
            emit({
                "method": "turn/completed",
                "params": {
                    "threadId": tid,
                    "turn": {"id": "turn-1", "status": "failed", "error": {"message": "Rate limit exceeded"}},
                },
            })
            continue
        if text_in == "__COMMENTARY__":
            emit({"method": "item/started", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "c-1", "type": "agentMessage", "phase": "commentary", "text": ""}}})
            emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-1", "itemId": "c-1", "delta": "我會先確認目前場景。"}})
            emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "c-1", "type": "agentMessage", "phase": "commentary", "text": "我會先確認目前場景。"}}})
            emit({"method": "item/started", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "cmd-1", "type": "commandExecution"}}})
            emit({"method": "item/started", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "f-1", "type": "agentMessage", "phase": "final_answer", "text": ""}}})
            emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-1", "itemId": "f-1", "delta": "真正回覆"}})
            emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "f-1", "type": "agentMessage", "phase": "final_answer", "text": "真正回覆"}}})
            emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed", "error": None}}})
            continue
        if text_in == "__COMMENTARY_ONLY__":
            emit({"method": "item/started", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "c-1", "type": "agentMessage", "phase": "commentary", "text": ""}}})
            emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "c-1", "type": "agentMessage", "phase": "commentary", "text": "只有旁白"}}})
            emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed", "error": None}}})
            continue
        emit({"method": "item/started", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "cmd-1", "type": "commandExecution"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-1", "itemId": "m-1", "delta": "Part 1: "}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-1", "itemId": "m-1", "delta": text_in}})
        emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "m-1", "type": "agentMessage", "text": f"Part 1: {text_in}"}}})
        if text_in == "__MULTI__":
            emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "m-2", "type": "agentMessage", "text": "Part 2: final"}}})
        emit({"method": "item/completed", "params": {"threadId": tid, "turnId": "turn-1", "item": {"id": "r-1", "type": "reasoning", "text": "private"}}})
        emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed", "error": None}}})
"""


def _install_fake_codex(tmp_path: Path, monkeypatch) -> Path:
    binary = tmp_path / "codex"
    binary.write_text(_FAKE_APP_SERVER, encoding="utf-8")
    binary.chmod(0o700)
    monkeypatch.setenv("CODEX_BIN", str(binary))
    return binary


def _read_rpc_log(tmp_path: Path) -> list[dict]:
    p = tmp_path / "rpc_log.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize("mode,enabled,sandbox_mode,sandbox_policy_type", [
    ("plan", True, "read-only", "readOnly"),
    ("plan", False, "read-only", "readOnly"),
    ("code", True, "workspace-write", "workspaceWrite"),
    ("code", False, "danger-full-access", "dangerFullAccess"),
])
async def test_codex_persistent_turn_resume(
    tmp_path, monkeypatch, mode, enabled, sandbox_mode, sandbox_policy_type
):
    _install_fake_codex(tmp_path, monkeypatch)
    cs = ChatState(str(tmp_path), agent="codex", codex_effort="ultra", mode=mode, has_session=True)
    cfg = Config(
        codex_sandbox=enabled,
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[42]),
        agy=AgyConfig(default_workdir=str(tmp_path), stream_mode=True, system_prompt="一律繁體中文"),
    )
    try:
        # Turn 1: starts app-server, calls thread/start + turn/start, syncs AGENTS.md
        events: list[StreamEvent] = []

        async def on_event(ev: StreamEvent) -> None:
            events.append(ev)

        msg = InboundMessage(update_id=1, chat_id=42, user_id=42, message_id=1, text="--help")
        text, code = await execute_agy(AsyncMock(), 42, msg, cs, cfg, "unused", on_event=on_event)
        assert code == 0
        assert text == "Part 1: --help"
        assert cs.codex_thread == "aaaaaaaa-1111-2222-3333-444444444444"
        assert (tmp_path / "AGENTS.md").exists()
        assert "一律繁體中文" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        assert any(e.kind == "tool" and e.tool_name == "run_command" for e in events)
        assert any(e.kind == "text" and "Part 1:" in e.text for e in events)
        assert any(e.kind == "result" for e in events)

        # Turn 2: reuses warm worker AND loaded thread (no redundant thread/start or thread/resume)
        text2, code2 = await execute_agy(AsyncMock(), 42, msg, cs, cfg, "unused")
        assert code2 == 0 and text2 == "Part 1: --help"
        calls = _read_rpc_log(tmp_path)
        methods = [c.get("method") for c in calls]
        assert methods.count("initialize") == 1
        assert methods.count("thread/start") == 1
        assert methods.count("thread/resume") == 0
        assert methods.count("turn/start") == 2

        turn_start = [c for c in calls if c.get("method") == "turn/start"][-1]["params"]
        assert turn_start["effort"] == "ultra"
        assert turn_start["model"] == "gpt-6.3-astra"
        assert turn_start["sandboxPolicy"]["type"] == sandbox_policy_type
        # User prompt must NOT have system_prompt prepended to it
        assert turn_start["input"][0]["text"] == "--help"

        thread_start = [c for c in calls if c.get("method") == "thread/start"][0]["params"]
        assert thread_start["sandbox"] == sandbox_mode
        assert thread_start["approvalPolicy"] == "never"

        # Turn 3: after invalidating worker, thread/resume is called with saved thread_id
        await CODEX_WORKER_POOL.invalidate(str(tmp_path))
        text3, code3 = await execute_agy(AsyncMock(), 42, msg, cs, cfg, "unused")
        assert code3 == 0 and text3 == "Part 1: --help"
        calls = _read_rpc_log(tmp_path)
        resume_calls = [c for c in calls if c.get("method") == "thread/resume"]
        assert len(resume_calls) == 1
        assert resume_calls[0]["params"]["threadId"] == cs.codex_thread
    finally:
        await CODEX_WORKER_POOL.close_all()


async def test_codex_multi_message_images_and_error_surfacing(tmp_path, monkeypatch):
    _install_fake_codex(tmp_path, monkeypatch)
    inbox = tmp_path / ".bridge-inbox"
    inbox.mkdir()
    img = inbox / "photo_1.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0test")

    cs = ChatState(str(tmp_path), agent="codex", codex_effort="medium", mode="code")
    cfg = Config(
        codex_sandbox=True,
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[42]),
        agy=AgyConfig(default_workdir=str(tmp_path), stream_mode=True),
    )
    try:
        # Multi agentMessage accumulation
        msg_multi = InboundMessage(update_id=1, chat_id=42, user_id=42, message_id=1, text="__MULTI__")
        text, code = await execute_agy(AsyncMock(), 42, msg_multi, cs, cfg, "unused")
        assert code == 0
        assert "Part 1: __MULTI__" in text
        assert "Part 2: final" in text

        # Local image attachment
        msg_img = InboundMessage(
            update_id=2, chat_id=42, user_id=42, message_id=2,
            text=f"看看這張圖 [Photo: {img} — 1KB]",
        )
        text, code = await execute_agy(AsyncMock(), 42, msg_img, cs, cfg, "unused")
        assert code == 0
        turn_calls = [c for c in _read_rpc_log(tmp_path) if c.get("method") == "turn/start"]
        img_inputs = [i for i in turn_calls[-1]["params"]["input"] if i.get("type") == "localImage"]
        assert len(img_inputs) == 1
        assert img_inputs[0]["path"] == str(img.resolve())

        # Real error surfacing (not hidden behind generic string)
        msg_fail = InboundMessage(update_id=3, chat_id=42, user_id=42, message_id=3, text="__FAIL__")
        text, code = await execute_agy(AsyncMock(), 42, msg_fail, cs, cfg, "unused")
        assert code == 1
        assert "Rate limit exceeded" in text

        # Commentary preamble is suppressed from stream events and final reply when final_answer exists
        events: list[StreamEvent] = []

        async def on_event(ev: StreamEvent) -> None:
            events.append(ev)

        msg_comm = InboundMessage(update_id=4, chat_id=42, user_id=42, message_id=4, text="__COMMENTARY__")
        text, code = await execute_agy(AsyncMock(), 42, msg_comm, cs, cfg, "unused", on_event=on_event)
        assert code == 0
        assert text == "真正回覆"
        text_events = [e.text for e in events if e.kind == "text"]
        assert text_events == ["真正回覆"]
        assert any(e.kind == "tool" and e.tool_name == "run_command" for e in events)

        # Fallback to commentary if a turn emits no final_answer
        msg_comm_only = InboundMessage(update_id=5, chat_id=42, user_id=42, message_id=5, text="__COMMENTARY_ONLY__")
        text, code = await execute_agy(AsyncMock(), 42, msg_comm_only, cs, cfg, "unused")
        assert code == 0
        assert text == "只有旁白"
    finally:
        await CODEX_WORKER_POOL.close_all()


def test_sanitize_and_sync_agents_md(tmp_path):
    raw = (
        "請一律使用繁體中文回覆。\n\n"
        "【圖片生成與修圖規則】\n"
        "1. 請直接呼叫內建的 `image-generator` subagent（`TypeName=\"image-generator\"`）。\n"
        "2. 複製到 ./.bridge-outbox/。\n"
    )
    cleaned = sanitize_codex_system_prompt(raw)
    assert "繁體中文" in cleaned
    assert "image-generator" not in cleaned
    assert ".bridge-outbox" in cleaned

    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text("# User custom notes\n", encoding="utf-8")
    sync_codex_instructions(str(tmp_path), cleaned)
    content = agents_md.read_text(encoding="utf-8")
    assert "# User custom notes" in content
    assert "繁體中文" in content

    # Removing system prompt preserves user notes
    sync_codex_instructions(str(tmp_path), "")
    assert agents_md.read_text(encoding="utf-8").strip() == "# User custom notes"


def test_extract_local_images_rejects_escape(tmp_path):
    outside = tmp_path.parent / "outside.jpg"
    inside = tmp_path / "inside.png"
    inside.write_bytes(b"png")
    found = extract_local_images(f"[Photo: {outside} — 1KB] [Photo: {inside} — 1KB]", str(tmp_path))
    assert found == [str(inside.resolve())]
