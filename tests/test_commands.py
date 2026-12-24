"""Unit tests for src.commands — bridge command handlers."""
from __future__ import annotations

from src.commands import handle_callback, handle_text_command
from src.config import AgyConfig, Config, TelegramConfig
from src.state import ChatState
from src.telegram import CallbackQuery


def _cfg(model: str = "", mode: str = "code") -> Config:
    return Config(
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[42]),
        agy=AgyConfig(default_workdir="/tmp", model=model, mode=mode),
    )


def _state() -> ChatState:
    return ChatState(chat_dir="/tmp/chat")


class _FakeMsg:
    def __init__(self, text: str, chat_id: int = 42, user_id: int = 42) -> None:
        self.text = text
        self.chat_id = chat_id
        self.user_id = user_id


async def test_start_command() -> None:
    reply = await handle_text_command(_FakeMsg("/start"), _state(), _cfg())
    assert reply is not None
    assert "Welcome" in reply.text


async def test_help_command() -> None:
    reply = await handle_text_command(_FakeMsg("/help"), _state(), _cfg())
    assert reply is not None
    assert "Commands" in reply.text


async def test_info_shows_default_model() -> None:
    reply = await handle_text_command(_FakeMsg("/info"), _state(), _cfg(model="gemini-2.5-pro"))
    assert reply is not None
    assert "gemini-2.5-pro" in reply.text


async def test_info_no_session() -> None:
    reply = await handle_text_command(_FakeMsg("/info"), _state(), _cfg())
    assert reply is not None
    assert "fresh" in reply.text.lower()


async def test_thinking_not_available() -> None:
    reply = await handle_text_command(_FakeMsg("/thinking on"), _state(), _cfg())
    assert reply is not None
    assert "not available" in reply.text.lower()


async def test_model_picker() -> None:
    reply = await handle_text_command(_FakeMsg("/model"), _state(), _cfg(model="gemini-2.5-pro"))
    assert reply is not None
    assert reply.keyboard is not None


async def test_model_set() -> None:
    cs = _state()
    reply = await handle_text_command(_FakeMsg("/model gemini-2.5-pro"), cs, _cfg())
    assert reply is not None
    assert cs.model == "gemini-2.5-pro"


async def test_reset_clears_session() -> None:
    cs = _state()
    cs.has_session = True
    reply = await handle_text_command(_FakeMsg("/reset"), cs, _cfg())
    assert reply is not None
    assert cs.has_session is False


async def test_unknown_returns_none() -> None:
    reply = await handle_text_command(_FakeMsg("hello world"), _state(), _cfg())
    assert reply is None


async def test_callback_nav_settings() -> None:
    cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=42, message_id=1, data="nav:settings")
    reply = await handle_callback(cq, _state(), _cfg())
    assert reply.keyboard is not None


async def test_callback_model_choice() -> None:
    cs = _state()
    cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=42, message_id=1, data="m:gemini-4-neon-high")
    reply = await handle_callback(cq, cs, _cfg())
    assert cs.model == "gemini-4-neon-high"
    assert "gemini-4-neon-high" in reply.toast


def test_bot_commands_menu() -> None:
    from datetime import datetime, timezone
    from src.commands import BOT_COMMANDS, DEFAULT_MODEL, MODEL_CHOICES, _format_usage_output

    assert DEFAULT_MODEL == "gemini-4-neon-high"
    assert DEFAULT_MODEL in MODEL_CHOICES
    assert [c["command"] for c in BOT_COMMANDS] == ["agent", "model", "usage", "reset"]
    now = datetime(2026, 11, 27, 6, 20, 0, tzinfo=timezone.utc)
    out = _format_usage_output(
        "Gemini Models\tWeekly Limit Remaining\t87%\t2026-12-01T01:22:03Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t35%\t2026-11-27T06:51:00Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t12%\t2026-11-27T10:35:00Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z",
        now=now,
    )
    assert out.startswith("📊 <b>Model Quota</b>")
    assert "<b>Gemini</b>" in out
    assert "<b>Claude &amp; GPT</b>" in out
    assert "🟢 <code>Weekly █████████░  87%</code> · <code>3d 19h</code>" in out
    assert "🟡 <code>5-Hour ████░░░░░░  35%</code> · <code>31m</code>" in out
    assert "🔴 <code>Weekly █░░░░░░░░░  12%</code> · <code>4h 15m</code>" in out
    assert "🟢 <code>5-Hour ██████████ 100%</code>" in out
    assert "1970" not in out
    assert "<i>Updated " in out


def test_format_usage_output_edge_cases() -> None:
    from src.commands import _format_usage_output

    assert _format_usage_output("") == "(no usage data)"
    assert _format_usage_output("raw unstructured text") == "raw unstructured text"


async def test_usage_command_returns_html_without_keyboard(monkeypatch) -> None:
    from src import commands as cmd_mod

    async def _fake_fetch() -> str:
        return cmd_mod._format_usage_output(
            "Gemini Models\tWeekly Limit Remaining\t93%\t2026-12-03T07:13:10Z"
        )

    monkeypatch.setattr(cmd_mod, "_fetch_usage", _fake_fetch)
    reply = await handle_text_command(_FakeMsg("/usage"), _state(), _cfg())
    assert reply is not None
    assert reply.parse_mode == "HTML"
    assert reply.keyboard is None
    assert "<b>Gemini</b>" in reply.text


async def test_usage_command_error_uses_plain_text(monkeypatch) -> None:
    from src import commands as cmd_mod

    async def _fake_fetch() -> str:
        return "⚠️ /usage timed out."

    monkeypatch.setattr(cmd_mod, "_fetch_usage", _fake_fetch)
    reply = await handle_text_command(_FakeMsg("/usage"), _state(), _cfg())
    assert reply is not None
    assert reply.parse_mode is None
    assert reply.keyboard is None


async def test_callback_reset() -> None:
    cs = _state()
    cs.has_session = True
    cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=42, message_id=1, data="R")
    reply = await handle_callback(cq, cs, _cfg())
    assert cs.has_session is False
    assert "reset" in reply.toast.lower()


async def test_callback_mode_choice() -> None:
    cs = _state()
    cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=42, message_id=1, data="M:plan")
    reply = await handle_callback(cq, cs, _cfg())
    assert cs.mode == "plan"
    assert "plan" in reply.toast.lower()


async def test_group_non_admin_blocked_from_mutating_commands() -> None:
    from src.telegram import InboundMessage

    cfg = Config(
        telegram=TelegramConfig(
            bot_token="t",
            allowed_user_ids=[42],
            allowed_chat_ids=[-1001],
            group_require_mention=True,
            group_allow_all_members=True,
        ),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code"),
    )
    cs = _state()
    cs.has_session = True
    cs.photo_enabled = True

    for text in ("/agent", "/agent codex", "/reset", "/model gemini-4-neon-high", "/mode plan", "/settings", "/image off", "/files clean"):
        msg = InboundMessage(update_id=1, chat_id=-1001, user_id=999, text=text, chat_type="supergroup")
        rep = await handle_text_command(msg, cs, cfg)
        assert rep is not None
        assert "restricted to bot admins" in rep.text

    # State must remain untouched
    assert cs.has_session is True
    assert cs.model == ""
    assert cs.mode == ""
    assert cs.photo_enabled is True

    # Read-only commands still work for group members
    for text in ("/status", "/id", "/help", "/image"):
        msg = InboundMessage(update_id=2, chat_id=-1001, user_id=999, text=text, chat_type="supergroup")
        rep = await handle_text_command(msg, cs, cfg)
        assert rep is not None
        assert "restricted" not in rep.text

    # Admin in the same group can still run mutating commands
    admin_msg = InboundMessage(update_id=3, chat_id=-1001, user_id=42, text="/reset", chat_type="supergroup")
    admin_rep = await handle_text_command(admin_msg, cs, cfg)
    assert admin_rep is not None and "reset" in admin_rep.text.lower()
    assert cs.has_session is False


async def test_agent_switch_and_reset(tmp_path) -> None:
    from src.state import State, load_state, save_state

    cs = ChatState(chat_dir=str(tmp_path / "42"), has_session=True)
    cfg = _cfg()
    picker = await handle_text_command(_FakeMsg("/agent@bot"), cs, cfg)
    assert [b["callback_data"] for b in picker.keyboard[0]] == ["a:agy", "a:codex"]
    cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=42,
                       message_id=1, data="a:codex")
    await handle_callback(cq, cs, cfg)
    assert cs.agent == "codex" and not cs.session_active
    await handle_text_command(_FakeMsg("/agent invalid"), cs, cfg)
    cs.codex_thread = "11111111-1111-1111-1111-111111111111"
    path = tmp_path / "state.json"
    state = State(chats={42: cs})
    state.publish_settings(cs)
    save_state(path, state)
    cs = load_state(path, tmp_path).chats[42]
    assert cs.agent == "codex" and cs.session_active
    await handle_text_command(_FakeMsg("/reset"), cs, cfg)
    assert not cs.codex_thread
    await handle_text_command(_FakeMsg("/agent agy"), cs, cfg)
    assert cs.agent == "agy" and cs.session_active


async def test_codex_effort_picker_and_restrictions():
    cs = ChatState(chat_dir="/tmp/42", agent="codex", model="gemini-test")
    cfg = _cfg()

    async def tap(data, uid=42):
        cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=42, user_id=uid,
                           message_id=1, data=data)
        return await handle_callback(cq, cs, cfg)

    picker = await handle_text_command(_FakeMsg("/model"), cs, cfg)
    assert picker.keyboard == (await tap("nav:model")).keyboard
    assert "gpt-6.3-astra" in picker.text
    levels = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
    assert [r[0]["callback_data"] for r in picker.keyboard[:-1]] == ["effort:" + x for x in levels]
    for level in levels:
        reply = await tap("effort:" + level)
        assert level in reply.text and cs.codex_effort == level
    for data in ("c:gpt-6.2-sol", "m:_DEFAULT", "effort:bad"):
        await tap(data)
    await tap("effort:low", 999)
    for text, uid in (("/model gpt-6.2-sol", 42), ("/thinking low", 999), ("/model high", 999)):
        await handle_text_command(_FakeMsg(text, user_id=uid), cs, cfg)
    assert cs.codex_effort == "persistent" and cs.model == "gemini-test"
    await handle_text_command(_FakeMsg("/model gpt-6.3-astra max"), cs, cfg)
    assert cs.codex_effort == "max"
    status = await handle_text_command(_FakeMsg("/status"), cs, cfg)
    assert "gpt-6.3-astra" in status.text and "max" in status.text
    await handle_text_command(_FakeMsg("/model default"), cs, cfg)
    assert cs.codex_effort == "medium"
    await tap("a:agy")
    await tap("effort:low")
    assert cs.codex_effort == "medium" and cs.model == "gemini-test"


async def test_codex_usage_and_unavailable(monkeypatch):
    from unittest.mock import AsyncMock

    query = AsyncMock(return_value={"rateLimits": {
        "primary": {"usedPercent": 9, "windowDurationMins": 300, "resetsAt": 2000000000},
        "secondary": {"usedPercent": 100, "windowDurationMins": 10080},
    }})
    agy = AsyncMock()
    monkeypatch.setattr("src.commands.codex_info", query)
    monkeypatch.setattr("src.commands._fetch_usage", agy)
    cs = ChatState(chat_dir="/tmp/42", agent="codex")
    for cmd in ("/usage", "/usege@bot"):
        reply = await handle_text_command(_FakeMsg(cmd), cs, _cfg())
        assert "Codex" in reply.text and "91%" in reply.text and " 0%" in reply.text
        assert "Weekly" in reply.text and "Resets in" in reply.text
        query.assert_called_with("account/rateLimits/read")
    query.return_value = {}
    reply = await handle_text_command(_FakeMsg("/usage"), cs, _cfg())
    assert "Codex quota unavailable" in reply.text
    agy.assert_not_awaited()


async def test_global_settings_admin_and_chat_isolation(tmp_path):
    from src.daemon import _ensure_chat_state
    from src.state import State, load_state, save_state

    cfg = Config(telegram=TelegramConfig(bot_token="t", allowed_user_ids=[11, 42],
                 admin_user_ids=[42], group_allow_all_members=True, allowed_chat_ids=[-1, -2]),
                 agy=AgyConfig())
    state = State()
    dm, group, other = [_ensure_chat_state(state, n, tmp_path) for n in (42, -1, -2)]
    other.has_session = True
    other.codex_thread = "aaaaaaaa-1111-2222-3333-444444444444"

    async def tap(uid, data):
        cq = CallbackQuery(update_id=1, callback_query_id="q", chat_id=-1, user_id=uid,
                           message_id=1, data=data, chat_type="group")
        return await handle_callback(cq, group, cfg, state=state)

    for uid in (11, 99):
        for chat_id in (-1, uid):
            for cmd in ("/agent codex", "/mode plan", "/model test", "/settings"):
                reply = await handle_text_command(_FakeMsg(cmd, chat_id, uid), group, cfg, state=state)
                assert "restricted" in reply.text
        for data in ("a:codex", "M:plan", "m:gemini-4-neon-high", "nav:model"):
            assert (await tap(uid, data)).toast == "Admin only"
    assert group.agent == "agy" and not group.mode and not group.model
    await handle_text_command(_FakeMsg("/model agy-test"), dm, cfg, state=state)
    await tap(42, "a:codex")
    await tap(42, "M:plan")
    await handle_text_command(_FakeMsg("/model xhigh", -1), group, cfg, state=state)
    await handle_text_command(_FakeMsg("/reset"), dm, cfg, state=state)
    assert other.has_session and other.codex_thread and not dm.codex_thread
    path = tmp_path / "state.json"
    save_state(path, state)
    restored = load_state(path, tmp_path)
    new_chat = _ensure_chat_state(restored, -3, tmp_path)
    for cs in (dm, group, other, new_chat, restored.chats[-2]):
        assert (cs.agent, cs.mode, cs.model, cs.codex_effort) == ("codex", "plan", "agy-test", "xhigh")
    await handle_text_command(_FakeMsg("/agent agy"), dm, cfg, state=state)
    assert group.agent == other.agent == "agy"
