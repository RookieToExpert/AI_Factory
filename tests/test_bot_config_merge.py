"""Offline tests for lossless role/bot merging and strict validation in save_bot_config."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import yaml
import pytest

from devflow.config import load_config
from devflow.project_admin import save_bot_config, save_role_config
from tests.test_web_console import _write_temp_config


def _seed_rich_dev_role(tmp_path: Path) -> Path:
    cfg_path, _ = _write_temp_config(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["roles"]["dev"] = {
        "cli": "codex",
        "model": "gpt-6.2-astra",
        "effort": "high",
        "timeout_sec": 2400,
        "idle_timeout_sec": 240,
        "heartbeat_sec": 300,
        "service_tier": "priority",
        "name": "主开发",
        "description": "负责代码实现",
        "system_prompt": "遵守单测红线",
        "mode": "workspace_write",
        "custom_extra_key": "keep_me",
        "fallback": [
            {
                "cli": "codex",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "timeout_sec": 1800,
                "idle_timeout_sec": 210,
                "heartbeat_sec": 250,
                "service_tier": "flex",
                "system_prompt": "备用模型指令",
            },
            {
                "cli": "agy",
                "model": "openrouter/anthropic/claude-4",
                "effort": "medium",
                "timeout_sec": 1500,
            },
        ],
    }
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.chmod(cfg_path, 0o640)
    return cfg_path


def test_identity_only_update_preserves_fallback_timeouts_tier_and_unknown_keys(tmp_path: Path):
    cfg_path = _seed_rich_dev_role(tmp_path)

    res = save_bot_config(
        cfg_path,
        "dev",
        {
            "name": "全栈开发",
            "description": "更新后的描述",
            "system_prompt": "新的提示词",
            "mode": "workspace_write",
        },
    )

    assert res["name"] == "全栈开发"
    assert res["cli"] == "codex"
    assert res["model"] == "gpt-6.2-astra"
    assert res["effort"] == "high"
    assert res["timeout_sec"] == 2400
    assert res["idle_timeout_sec"] == 240
    assert res["heartbeat_sec"] == 300
    assert res["service_tier"] == "priority"
    assert len(res["fallback"]) == 2
    assert res["fallback"][0]["timeout_sec"] == 1800
    assert res["fallback"][0]["idle_timeout_sec"] == 210
    assert res["fallback"][0]["heartbeat_sec"] == 250
    assert res["fallback"][0]["service_tier"] == "flex"
    assert res["fallback"][0]["system_prompt"] == "备用模型指令"

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert raw["roles"]["dev"]["custom_extra_key"] == "keep_me"

    reloaded = load_config(cfg_path)
    dev = reloaded.roles["dev"]
    assert dev.timeout_sec == 2400
    assert dev.service_tier == "priority"
    assert len(dev.fallback) == 2
    assert dev.fallback[0].timeout_sec == 1800
    assert dev.fallback[0].service_tier == "flex"
    assert dev.fallback[0].system_prompt == "备用模型指令"


def test_model_only_update_preserves_identity_and_inherits_fallback_advanced_keys(tmp_path: Path):
    cfg_path = _seed_rich_dev_role(tmp_path)

    res = save_role_config(
        cfg_path,
        "dev",
        {
            "cli": "codex",
            "model": "openrouter/openai/gpt-6.3",
            "effort": "max",
            "timeout_sec": "2600",
            "fallback": [
                {"cli": "codex", "model": "gpt-6.2-sol", "effort": "max"},
                {"cli": "agy", "model": "openrouter/anthropic/claude-4", "effort": "high"},
            ],
        },
    )

    assert res["name"] == "主开发"
    assert res["description"] == "负责代码实现"
    assert res["system_prompt"] == "遵守单测红线"
    assert res["mode"] == "workspace_write"
    assert res["service_tier"] == "priority"
    assert res["model"] == "openrouter/openai/gpt-6.3"
    assert res["effort"] == "max"
    assert res["timeout_sec"] == 2600
    assert res["fallback"][0]["effort"] == "max"
    assert res["fallback"][0]["timeout_sec"] == 1800
    assert res["fallback"][0]["service_tier"] == "flex"
    assert res["fallback"][0]["system_prompt"] == "备用模型指令"
    assert res["fallback"][1]["model"] == "openrouter/anthropic/claude-4"
    assert res["fallback"][1]["timeout_sec"] == 1500

    reloaded = load_config(cfg_path)
    dev = reloaded.roles["dev"]
    assert dev.model == "openrouter/openai/gpt-6.3"
    assert dev.effort == "max"
    assert dev.name == "主开发"
    assert dev.fallback[0].effort == "max"
    assert dev.fallback[0].timeout_sec == 1800
    assert dev.fallback[0].service_tier == "flex"


def test_explicit_clear_service_tier_timeouts_and_fallback(tmp_path: Path):
    cfg_path = _seed_rich_dev_role(tmp_path)

    res = save_bot_config(
        cfg_path,
        "dev",
        {
            "service_tier": "",
            "timeout_sec": None,
            "fallback": [],
        },
    )
    assert res["service_tier"] == ""
    assert res["timeout_sec"] == 1200  # load_config default
    assert res["fallback"] == []

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "service_tier" not in raw["roles"]["dev"]
    assert "timeout_sec" not in raw["roles"]["dev"]
    assert raw["roles"]["dev"]["fallback"] == []

    reloaded = load_config(cfg_path)
    assert reloaded.roles["dev"].service_tier == ""
    assert reloaded.roles["dev"].timeout_sec == 1200
    assert reloaded.roles["dev"].fallback == ()

    # Re-add fallback then clear with None
    save_bot_config(cfg_path, "dev", {"fallback": [{"cli": "codex", "model": "gpt-6.2-sol", "effort": "high"}]})
    save_bot_config(cfg_path, "dev", {"fallback": None, "service_tier": None})
    reloaded2 = load_config(cfg_path)
    assert reloaded2.roles["dev"].fallback == ()


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"fallback": [{"cli": "codex", "model": "gpt-6.2-sol"}]},  # missing effort
        {"cli": "invalid_cli"},
        {"effort": "ultra"},
        {"model": ""},
        {"model": "   "},
        {"model": "gpt 5"},
        {"timeout_sec": 0},
        {"timeout_sec": -10},
        {"timeout_sec": True},
        {"idle_timeout_sec": False},
        {"heartbeat_sec": "0"},
        {"fallback": [{"cli": "bad", "model": "m", "effort": "high"}]},
        {"fallback": [{"cli": "codex", "model": "m", "effort": "bad"}]},
        {"fallback": [{"cli": "codex", "model": "m 1", "effort": "high"}]},
        {"fallback": [{"cli": "codex", "model": "m", "effort": "high", "timeout_sec": True}]},
        {"fallback": [{"cli": "codex", "model": "m", "effort": "high", "timeout_sec": 0}]},
        {"cli": None},
        {"model": None},
        {"effort": None},
    ],
)
def test_invalid_bot_payloads_reject_without_mutating_file(tmp_path: Path, bad_payload: dict):
    cfg_path = _seed_rich_dev_role(tmp_path)
    before_bytes = cfg_path.read_bytes()
    before_mode = stat.S_IMODE(cfg_path.stat().st_mode)

    with pytest.raises(ValueError):
        save_bot_config(cfg_path, "dev", bad_payload)

    assert cfg_path.read_bytes() == before_bytes
    assert stat.S_IMODE(cfg_path.stat().st_mode) == before_mode
    assert list(tmp_path.glob("*.tmp")) == []
