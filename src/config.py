"""Loader and validator for config.json."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    """Raised when config.json is missing, malformed, or fails validation."""


_MODEL_RE = re.compile(r"^[a-zA-Z0-9._][a-zA-Z0-9._\-]*$")
_AUTO_COMPACT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[KkMm%]?$")
_VALID_MODES = frozenset({"code", "plan"})
_VALID_ROUTINGS = frozenset({"pass", "warn", "hold", "block"})


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    allowed_user_ids: list[int]
    allowed_chat_ids: list[int] = field(default_factory=list)
    group_require_mention: bool = False
    group_allow_all_members: bool = False
    admin_user_ids: list[int] | None = None

    @property
    def settings_admins(self) -> list[int]:
        return self.allowed_user_ids[:1] if self.admin_user_ids is None else self.admin_user_ids


@dataclass(frozen=True)
class AgyConfig:
    chats_root: str = ""
    default_workdir: str = ""
    model: str = ""
    mode: str = "code"  # "code" (auto) | "plan" (read-only sandbox)
    auto_compact: str = ""  # AGY_CLI_AUTO_COMPACT_OVERRIDE, e.g. "200K", "50%"
    model_prefixes: list[str] = field(default_factory=list)
    stream_mode: bool = True  # persistent stream-json worker + live Telegram streaming
    settings: dict[str, Any] = field(default_factory=dict)  # inline JSON passed to --settings
    system_prompt: str = ""  # synced to {chat_dir}/GEMINI.md as an always-on agy rule


@dataclass
class CategoryConfig:
    mime_types: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    max_size_bytes: int = 52_428_800
    routing: str = "block"  # pass | warn | hold | block


@dataclass
class MediaSafetyConfig:
    max_photo_bytes: int = 20_971_520
    max_file_bytes: int = 52_428_800
    categories: dict[str, CategoryConfig] = field(default_factory=dict)
    default_routing: str = "block"


@dataclass
class QueueConfig:
    max_depth: int = 10
    max_per_user: int = 5
    cooldown_seconds: int = 2


@dataclass
class MemoryConfig:
    limit_bytes: int = 805_306_368
    check_interval_loops: int = 30


@dataclass
class InboxConfig:
    max_age_hours: int = 24
    max_total_bytes: int = 524_288_000


@dataclass
class SafetyConfig:
    media: MediaSafetyConfig = field(default_factory=MediaSafetyConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    inbox: InboxConfig = field(default_factory=InboxConfig)


@dataclass(frozen=True)
class Config:
    telegram: TelegramConfig
    agy: AgyConfig
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    codex_sandbox: bool = True
    codex_system_prompt: str = ""


def load_config(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"config not found at {path}")

    try:
        raw: Any = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"config root must be a JSON object in {path}")

    tg_raw = raw.get("telegram")
    if tg_raw is None:
        tg_raw = {}
    elif not isinstance(tg_raw, dict):
        raise ConfigError("telegram section must be a JSON object")
    import os
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    bot_token = ""
    if cred_dir:
        token_file = Path(cred_dir) / "tg_bot_token"
        if token_file.exists():
            bot_token = token_file.read_text().strip()
            
    if not bot_token:
        bot_token = os.environ.get("AGY_TELEGRAM_BOT_TOKEN") or ""
        
    if not bot_token:
        bot_token = tg_raw.get("bot_token") or ""
        
    if not isinstance(bot_token, str) or not bot_token:
        raise ConfigError("telegram.bot_token must be a non-empty string")

    allowed_user_ids = tg_raw.get("allowed_user_ids") or []
    if not isinstance(allowed_user_ids, list) or not allowed_user_ids:
        raise ConfigError(
            "telegram.allowed_user_ids must be a non-empty list (default-deny)"
        )
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in allowed_user_ids):
        raise ConfigError("telegram.allowed_user_ids entries must be integers")

    admin_user_ids = tg_raw.get("admin_user_ids", allowed_user_ids[:1])
    if not isinstance(admin_user_ids, list) or not admin_user_ids or not all(
        type(uid) is int and uid > 0 and uid in allowed_user_ids for uid in admin_user_ids
    ):
        raise ConfigError("telegram.admin_user_ids must be a non-empty subset of allowed_user_ids")

    allowed_chat_ids = tg_raw.get("allowed_chat_ids") or []
    if not isinstance(allowed_chat_ids, list) or not all(
        isinstance(x, int) and not isinstance(x, bool) for x in allowed_chat_ids
    ):
        raise ConfigError("telegram.allowed_chat_ids must be a list of integers")

    raw_group_mention = tg_raw.get("group_require_mention")
    if raw_group_mention is None:
        group_require_mention = False
    elif isinstance(raw_group_mention, bool):
        group_require_mention = raw_group_mention
    else:
        raise ConfigError("telegram.group_require_mention must be a boolean")

    raw_group_all = tg_raw.get("group_allow_all_members")
    if raw_group_all is None:
        group_allow_all_members = False
    elif isinstance(raw_group_all, bool):
        group_allow_all_members = raw_group_all
    else:
        raise ConfigError("telegram.group_allow_all_members must be a boolean")

    a_raw = raw.get("agy")
    if a_raw is None:
        a_raw = {}
    elif not isinstance(a_raw, dict):
        raise ConfigError("agy section must be a JSON object")

    raw_model = a_raw.get("model")
    if raw_model is None:
        model = ""
    elif isinstance(raw_model, str):
        model = raw_model
    else:
        raise ConfigError("agy.model must be a string")
    if model and not _MODEL_RE.match(model):
        raise ConfigError(
            "agy.model must match ^[a-zA-Z0-9._][a-zA-Z0-9._-]*$ "
            "(no leading dash, no spaces) to be argv-safe"
        )

    mode = a_raw.get("mode")
    if mode is None:
        mode = "code"
    if not isinstance(mode, str) or mode not in _VALID_MODES:
        raise ConfigError(
            f"agy.mode must be one of {sorted(_VALID_MODES)}, got {mode!r}"
        )

    raw_auto_compact = a_raw.get("auto_compact")
    if raw_auto_compact is None:
        auto_compact = ""
    elif isinstance(raw_auto_compact, str):
        auto_compact = raw_auto_compact.strip()
    else:
        raise ConfigError("agy.auto_compact must be a string")
    if auto_compact and not _AUTO_COMPACT_RE.match(auto_compact):
        raise ConfigError(
            f"agy.auto_compact must look like '200K', '0.5M', '80%', or an integer, got {auto_compact!r}"
        )

    raw_prefixes = a_raw.get("model_prefixes")
    if raw_prefixes is None:
        model_prefixes: list[str] = []
    elif isinstance(raw_prefixes, list) and all(isinstance(p, str) for p in raw_prefixes):
        model_prefixes = [p for p in raw_prefixes if p]
    else:
        raise ConfigError("agy.model_prefixes must be a list of strings")

    raw_stream = a_raw.get("stream_mode")
    if raw_stream is None:
        stream_mode = True
    elif isinstance(raw_stream, bool):
        stream_mode = raw_stream
    else:
        raise ConfigError("agy.stream_mode must be a boolean")

    raw_settings = a_raw.get("settings")
    if raw_settings is None:
        agy_settings: dict[str, Any] = {}
    elif isinstance(raw_settings, dict):
        agy_settings = dict(raw_settings)
    else:
        raise ConfigError("agy.settings must be a JSON object")

    raw_system_prompt = a_raw.get("system_prompt")
    if raw_system_prompt is None:
        system_prompt = ""
    elif isinstance(raw_system_prompt, str):
        system_prompt = raw_system_prompt.strip()
    else:
        raise ConfigError("agy.system_prompt must be a string")

    codex_raw = _as_dict(raw.get("codex"), "codex")
    codex_sandbox = codex_raw.get("sandbox", True)
    if not isinstance(codex_sandbox, bool):
        raise ConfigError("codex.sandbox must be a boolean")

    raw_codex_sp = codex_raw.get("system_prompt")
    if raw_codex_sp is None:
        codex_system_prompt = ""
    elif isinstance(raw_codex_sp, str):
        codex_system_prompt = raw_codex_sp.strip()
    else:
        raise ConfigError("codex.system_prompt must be a string")

    return Config(
        codex_sandbox=codex_sandbox,
        codex_system_prompt=codex_system_prompt,
        telegram=TelegramConfig(
            bot_token=bot_token,
            allowed_user_ids=list(allowed_user_ids),
            admin_user_ids=admin_user_ids,
            allowed_chat_ids=list(allowed_chat_ids),
            group_require_mention=group_require_mention,
            group_allow_all_members=group_allow_all_members,
        ),
        agy=AgyConfig(
            chats_root=str(a_raw.get("chats_root") or ""),
            default_workdir=str(a_raw.get("default_workdir") or ""),
            model=model,
            mode=mode,
            auto_compact=auto_compact,
            model_prefixes=model_prefixes,
            stream_mode=stream_mode,
            settings=agy_settings,
            system_prompt=system_prompt,
        ),
        safety=_parse_safety(raw.get("safety")),
    )


def _as_dict(val: Any, name: str) -> dict[str, Any]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"{name} must be a JSON object")
    return val


def _as_int(val: Any, default: int, name: str, *, min_value: int = 1) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{name} must be an integer")
    if val < min_value:
        raise ConfigError(f"{name} must be >= {min_value}, got {val}")
    return val


def _as_routing(val: Any, default: str, name: str) -> str:
    if val is None:
        return default
    if not isinstance(val, str) or val not in _VALID_ROUTINGS:
        raise ConfigError(
            f"{name} must be one of {sorted(_VALID_ROUTINGS)}, got {val!r}"
        )
    return val


def _as_str_list(val: Any, name: str) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"{name} must be a list of strings")
    return list(val)


def _parse_safety(raw: Any) -> SafetyConfig:
    if raw is None:
        return SafetyConfig()
    safety_raw = _as_dict(raw, "safety")
    media_raw = _as_dict(safety_raw.get("media"), "safety.media")
    cats_raw = _as_dict(media_raw.get("categories"), "safety.media.categories")

    cats: dict[str, CategoryConfig] = {}
    for cat_name, cat_obj in cats_raw.items():
        cat_dict = _as_dict(cat_obj, f"safety.media.categories.{cat_name}")
        cats[cat_name] = CategoryConfig(
            mime_types=_as_str_list(
                cat_dict.get("mime_types"), f"safety.media.categories.{cat_name}.mime_types"
            ),
            extensions=_as_str_list(
                cat_dict.get("extensions"), f"safety.media.categories.{cat_name}.extensions"
            ),
            max_size_bytes=_as_int(
                cat_dict.get("max_size_bytes"),
                52_428_800,
                f"safety.media.categories.{cat_name}.max_size_bytes",
            ),
            routing=_as_routing(
                cat_dict.get("routing"),
                "block",
                f"safety.media.categories.{cat_name}.routing",
            ),
        )

    media = MediaSafetyConfig(
        max_photo_bytes=_as_int(
            media_raw.get("max_photo_bytes"), 20_971_520, "safety.media.max_photo_bytes"
        ),
        max_file_bytes=_as_int(
            media_raw.get("max_file_bytes"), 52_428_800, "safety.media.max_file_bytes"
        ),
        categories=cats,
        default_routing=_as_routing(
            media_raw.get("default_routing"), "block", "safety.media.default_routing"
        ),
    )

    queue_raw = _as_dict(safety_raw.get("queue"), "safety.queue")
    queue = QueueConfig(
        max_depth=_as_int(queue_raw.get("max_depth"), 10, "safety.queue.max_depth"),
        max_per_user=_as_int(queue_raw.get("max_per_user"), 5, "safety.queue.max_per_user"),
        cooldown_seconds=_as_int(
            queue_raw.get("cooldown_seconds"), 2, "safety.queue.cooldown_seconds"
        ),
    )

    mem_raw = _as_dict(safety_raw.get("memory"), "safety.memory")
    memory = MemoryConfig(
        limit_bytes=_as_int(mem_raw.get("limit_bytes"), 805_306_368, "safety.memory.limit_bytes"),
        check_interval_loops=_as_int(
            mem_raw.get("check_interval_loops"), 30, "safety.memory.check_interval_loops"
        ),
    )

    inbox_raw = _as_dict(safety_raw.get("inbox"), "safety.inbox")
    inbox = InboxConfig(
        max_age_hours=_as_int(
            inbox_raw.get("max_age_hours"), 24, "safety.inbox.max_age_hours", min_value=0
        ),
        max_total_bytes=_as_int(
            inbox_raw.get("max_total_bytes"), 524_288_000, "safety.inbox.max_total_bytes"
        ),
    )
    return SafetyConfig(media=media, queue=queue, memory=memory, inbox=inbox)
