"""Tests for src.config — load_config and validation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.config import (
    AgyConfig,
    Config,
    ConfigError,
    TelegramConfig,
    load_config,
)


def test_load_valid_config_returns_typed_dataclass(config_file: Path) -> None:
    cfg = load_config(config_file)
    assert isinstance(cfg, Config)
    assert isinstance(cfg.telegram, TelegramConfig)
    assert isinstance(cfg.agy, AgyConfig)
    assert cfg.telegram.bot_token == "1234:abcXYZ"
    assert cfg.telegram.allowed_user_ids == [99999999]
    assert cfg.telegram.allowed_chat_ids == []
    assert cfg.agy.default_workdir == "/tmp"
    assert cfg.agy.model == ""
    assert cfg.agy.mode == "code"


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.json")


def test_invalid_json_raises(tmp_path: Path) -> None:
    p = tmp_path / "bad.json"
    p.write_text("{ not valid json")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_config(p)


def test_missing_bot_token_raises(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["telegram"]["bot_token"] = ""
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="telegram.bot_token"):
        load_config(p)


def test_empty_allowed_user_ids_raises(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["telegram"]["allowed_user_ids"] = []
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="allowed_user_ids"):
        load_config(p)


def test_non_int_allowed_user_id_raises(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["telegram"]["allowed_user_ids"] = ["not-an-int"]
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="must be integers"):
        load_config(p)


def test_agy_defaults_applied_when_missing(tmp_path: Path, sample_config_dict: dict) -> None:
    del sample_config_dict["agy"]
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    cfg = load_config(p)
    assert cfg.agy.default_workdir == ""
    assert cfg.agy.model == ""
    assert cfg.agy.mode == "code"


def test_invalid_mode_raises(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["agy"]["mode"] = "invalid"
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="agy.mode"):
        load_config(p)


def test_model_injection_rejected(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["agy"]["model"] = "--evil-flag"
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="agy.model"):
        load_config(p)


def test_load_config_env_token_override(tmp_path: Path, sample_config_dict: dict, monkeypatch) -> None:
    monkeypatch.setenv("AGY_TELEGRAM_BOT_TOKEN", "env-token-xyz")
    sample_config_dict["telegram"]["bot_token"] = "config-token"
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    cfg = load_config(p)
    assert cfg.telegram.bot_token == "env-token-xyz"


def test_load_config_systemd_credential_override(tmp_path: Path, sample_config_dict: dict, monkeypatch) -> None:
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    token_file = cred_dir / "tg_bot_token"
    token_file.write_text("systemd-cred-token")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.setenv("AGY_TELEGRAM_BOT_TOKEN", "env-token")
    sample_config_dict["telegram"]["bot_token"] = "config-token"
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    cfg = load_config(p)
    assert cfg.telegram.bot_token == "systemd-cred-token"


def test_system_prompt_loaded_and_validated(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["agy"]["system_prompt"] = "  Always be concise.  "
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    cfg = load_config(p)
    assert cfg.agy.system_prompt == "Always be concise."

    sample_config_dict["agy"]["system_prompt"] = ["not-a-string"]
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="agy.system_prompt"):
        load_config(p)


def test_group_options_loaded_and_validated(tmp_path: Path, sample_config_dict: dict) -> None:
    sample_config_dict["telegram"]["group_require_mention"] = True
    sample_config_dict["telegram"]["group_allow_all_members"] = True
    p = tmp_path / "config.json"
    p.write_text(json.dumps(sample_config_dict))
    cfg = load_config(p)
    assert cfg.telegram.group_require_mention is True
    assert cfg.telegram.group_allow_all_members is True

    sample_config_dict["telegram"]["group_require_mention"] = "yes"
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="group_require_mention"):
        load_config(p)

    sample_config_dict["telegram"]["group_require_mention"] = True
    sample_config_dict["telegram"]["group_allow_all_members"] = 1
    p.write_text(json.dumps(sample_config_dict))
    with pytest.raises(ConfigError, match="group_allow_all_members"):
        load_config(p)


def test_settings_admins(config_file):
    data = json.loads(config_file.read_text())
    data["telegram"]["allowed_user_ids"] = [42, 43]
    config_file.write_text(json.dumps(data))
    assert load_config(config_file).telegram.settings_admins == [42]
    for invalid in ([], [44], [True], "42"):
        data["telegram"]["admin_user_ids"] = invalid
        config_file.write_text(json.dumps(data))
        with pytest.raises(ConfigError, match="admin_user_ids"):
            load_config(config_file)


def test_codex_sandbox_requires_explicit_boolean(config_file):
    assert load_config(config_file).codex_sandbox is True
    data = json.loads(config_file.read_text())
    data["codex"] = {"sandbox": False}
    config_file.write_text(json.dumps(data))
    assert load_config(config_file).codex_sandbox is False
    data["codex"]["sandbox"] = "false"
    config_file.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="codex.sandbox"):
        load_config(config_file)
