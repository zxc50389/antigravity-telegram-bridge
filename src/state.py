"""Atomic JSON-backed bridge state at ~/.antigravity/bridge/state.json.

Per-chat state tracks the chat working directory, whether a session exists,
and turn count. Agent, models and mode are global. agy resumes sessions by cwd/project,
while Codex resumes by thread UUID.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Defense against state.json tampering: chat_dir paths must look like a tail
# segment we generated ourselves (digits/letters/underscores/dashes, no slashes,
# no '..'). Real chat_ids are integers, so the dir name is the stringified id.
_CHAT_DIR_RE = re.compile(r"^-?[0-9]+$")

# Model overrides have to be argv-safe. The regex rejects any character
# that's not strictly needed for valid model identifiers (e.g. "gemini-3.5-flash").
# Crucially it forbids a leading `-` so a tampered state file can't inject flags.
_MODEL_RE = re.compile(r"^[a-zA-Z0-9._][a-zA-Z0-9._\-]*$")

AGENTS = ("agy", "codex")
CODEX_MODEL = "gpt-6.3-astra"
CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
DEFAULT_CODEX_EFFORT = "medium"


def safe_codex_effort(value: object) -> str:
    return value if isinstance(value, str) and value in CODEX_EFFORTS else DEFAULT_CODEX_EFFORT


_ALLOWED_MODES = frozenset({"", "code", "plan"})


@dataclass
class ChatState:
    chat_dir: str  # absolute path; verified-on-load to be under chats_root
    has_session: bool = False  # True after first successful agy turn
    model: str = ""  # "" → use cfg.agy.model
    mode: str = ""  # "" → use cfg.agy.mode; values: "code" | "plan"
    photo_enabled: bool = True  # toggle for photo processing
    turn_count: int = 0  # successful turns served on this chat

    agent: str = "agy"
    codex_thread: str = ""
    codex_effort: str = DEFAULT_CODEX_EFFORT

    @property
    def session_active(self) -> bool:
        return bool(self.codex_thread) if self.agent == "codex" else self.has_session

    def reset_session(self) -> None:
        if self.agent == "codex":
            self.codex_thread = ""
        else:
            self.has_session = False


def valid_thread(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value
    ))


@dataclass
class GlobalSettings:
    agent: str = "agy"
    model: str = ""
    codex_effort: str = DEFAULT_CODEX_EFFORT
    mode: str = ""

    @classmethod
    def from_chat(cls, cs: ChatState) -> GlobalSettings:
        return cls(cs.agent, cs.model, cs.codex_effort, cs.mode)

    def apply(self, cs: ChatState) -> None:
        cs.agent, cs.model = self.agent, self.model
        cs.codex_effort, cs.mode = self.codex_effort, self.mode


@dataclass
class State:
    last_update_id: int = 0
    chats: dict[int, ChatState] = field(default_factory=dict)
    settings: GlobalSettings = field(default_factory=GlobalSettings)

    def publish_settings(self, source: ChatState) -> None:
        self.settings = GlobalSettings.from_chat(source)
        for chat in self.chats.values():
            self.settings.apply(chat)


def is_valid_model(name: str) -> bool:
    return bool(name) and bool(_MODEL_RE.match(name))


def _safe_model(raw: object) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    return raw if _MODEL_RE.match(raw) else ""


def _safe_mode(raw: object) -> str:
    if isinstance(raw, str) and raw in _ALLOWED_MODES:
        return raw
    return ""


def _safe_turn_count(raw: object) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


def _safe_bool(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    return True


def _safe_chat_state(chats_root: Path, raw: dict) -> ChatState | None:
    chat_dir = raw.get("chat_dir")
    if not isinstance(chat_dir, str):
        return None
    p = Path(chat_dir)
    if not p.is_absolute():
        return None
    try:
        resolved = p.resolve()
        root_resolved = chats_root.resolve()
        if resolved.parent != root_resolved:
            return None
    except OSError:
        return None
    if not _CHAT_DIR_RE.match(p.name):
        return None
    return ChatState(
        chat_dir=str(p),
        agent=raw["agent"] if raw.get("agent") in AGENTS else "agy",
        codex_effort=safe_codex_effort(raw.get("codex_effort")),
        codex_thread=raw["codex_thread"] if valid_thread(raw.get("codex_thread")) else "",
        has_session=bool(raw.get("has_session", False)),
        model=_safe_model(raw.get("model", "")),
        mode=_safe_mode(raw.get("mode", "")),
        photo_enabled=_safe_bool(raw.get("photo_enabled", True)),
        turn_count=_safe_turn_count(raw.get("turn_count", 0)),
    )


def load_state(path: Path, chats_root: Path, *, admin_ids: list[int] | None = None) -> State:
    if not path.exists():
        return State()
    try:
        raw = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return State()
    if not isinstance(raw, dict):
        return State()
    chats_raw = raw.get("chats")
    if not isinstance(chats_raw, dict):
        chats_raw = {}
    chats: dict[int, ChatState] = {}
    for k, v in chats_raw.items():
        try:
            chat_id = int(k)
        except (TypeError, ValueError):
            continue
        if not isinstance(v, dict):
            continue
        cs = _safe_chat_state(chats_root, v)
        if cs is not None:
            chats[chat_id] = cs
    raw_uid = raw.get("last_update_id", 0)
    if isinstance(raw_uid, bool):
        last_update_id = 0
    else:
        try:
            last_update_id = max(0, int(raw_uid))
        except (TypeError, ValueError):
            last_update_id = 0
    # Migrate legacy overrides from a settings admin's private chat only.
    saved = raw.get("global_settings")
    settings = GlobalSettings()
    if isinstance(saved, dict):
        settings = GlobalSettings(
            agent=saved["agent"] if saved.get("agent") in AGENTS else "agy",
            model=_safe_model(saved.get("model")),
            codex_effort=safe_codex_effort(saved.get("codex_effort")),
            mode=_safe_mode(saved.get("mode")),
        )
    else:
        for uid in admin_ids or []:
            if uid in chats:
                settings = GlobalSettings.from_chat(chats[uid])
                break
    for chat in chats.values():
        settings.apply(chat)

    return State(
        settings=settings,
        last_update_id=last_update_id,
        chats=chats,
    )


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    chats_payload: dict[str, object] = {}
    for k, v in state.chats.items():
        entry = asdict(v)
        for key in GlobalSettings.__dataclass_fields__:
            entry.pop(key)
        chats_payload[str(k)] = entry
    payload = {
        "global_settings": asdict(state.settings),
        "last_update_id": state.last_update_id,
        "chats": chats_payload,
    }
    tmp.write_text(json.dumps(payload, indent=2))
    os.replace(tmp, path)
