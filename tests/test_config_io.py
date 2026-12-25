"""Offline tests for transactional YAML config persistence (devflow/config_io.py)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import yaml
import pytest

from devflow.config import load_config
from devflow.config_io import update_config_yaml
from devflow.project_admin import save_bot_config, save_project
from devflow.workflows import save_workflow
from tests.test_web_console import _write_temp_config


def test_validation_failures_preserve_bytes_mode_and_leave_no_tmp(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    os.chmod(cfg_path, 0o640)
    before_bytes = cfg_path.read_bytes()
    before_mode = stat.S_IMODE(cfg_path.stat().st_mode)
    assert before_mode == 0o640

    # 1. section_validate failure leaves original file untouched and no .tmp files
    def _bad_section(raw: dict) -> None:
        raise ValueError("section check failed")

    with pytest.raises(ValueError, match="section check failed"):
        update_config_yaml(
            cfg_path,
            lambda raw: raw["roles"]["dev"].update({"model": "mutated-model"}),
            section_validate=_bad_section,
        )
    assert cfg_path.read_bytes() == before_bytes
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640
    assert list(tmp_path.glob("*.tmp")) == []

    # 2. load_config failure (e.g. fallback missing effort -> KeyError wrapped as ValueError)
    with pytest.raises(ValueError, match="config validation failed"):
        update_config_yaml(
            cfg_path,
            lambda raw: raw["roles"]["dev"].update(
                {"fallback": [{"cli": "codex", "model": "gpt-6.2-sol"}]}
            ),
        )
    assert cfg_path.read_bytes() == before_bytes
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640
    assert list(tmp_path.glob("*.tmp")) == []
    # Baseline config still loads cleanly
    reloaded = load_config(cfg_path)
    assert reloaded.roles["dev"].model == "gpt-6.2-astra"


def test_successful_write_preserves_permissions_and_cleans_tmp(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    os.chmod(cfg_path, 0o640)

    def _mutate(raw: dict) -> str:
        raw["roles"]["dev"]["effort"] = "max"
        return "ok"

    res = update_config_yaml(cfg_path, _mutate)
    assert res == "ok"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640
    assert list(tmp_path.glob("*.tmp")) == []
    assert load_config(cfg_path).roles["dev"].effort == "max"


def test_concurrent_updates_preserve_all_roles_projects_and_workflows(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    os.chmod(cfg_path, 0o640)

    def _worker(idx: int) -> None:
        kind = idx % 3
        if kind == 0:
            save_bot_config(
                cfg_path,
                f"bot_{idx}",
                {"cli": "codex", "model": f"gpt-model-{idx}", "effort": "high", "mode": "read_only"},
            )
        elif kind == 1:
            save_project(
                cfg_path,
                f"proj_{idx}",
                {
                    "label": f"Project {idx}",
                    "repository": f"owner/proj-{idx}",
                    "aliases": [f"proj_{idx}"],
                    "test_commands": [["pytest", "-k", f"suite {idx}"]],
                    "deploy": {"type": "none"},
                },
            )
        else:
            save_workflow(
                cfg_path,
                f"wf_{idx}",
                {
                    "name": f"Workflow {idx}",
                    "description": f"desc {idx}",
                    "steps": [{"id": "s1", "kind": "agent_readonly", "bot_id": "supervisor"}],
                },
                {"supervisor", "dev", "audit", "release"},
            )

    total = 18
    with ThreadPoolExecutor(max_workers=total) as pool:
        futures = [pool.submit(_worker, i) for i in range(total)]
        for fut in futures:
            fut.result()

    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640
    assert list(tmp_path.glob("*.tmp")) == []
    cfg = load_config(cfg_path)
    for idx in range(total):
        kind = idx % 3
        if kind == 0:
            assert f"bot_{idx}" in cfg.roles
            assert cfg.roles[f"bot_{idx}"].model == f"gpt-model-{idx}"
        elif kind == 1:
            assert f"proj_{idx}" in cfg.projects
            assert cfg.projects[f"proj_{idx}"].test_commands == (("pytest", "-k", f"suite {idx}"),)
        else:
            assert f"wf_{idx}" in cfg.workflows


def test_baseline_invalid_minimal_config_allows_section_validated_write(tmp_path: Path, caplog):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"roles": {"supervisor": {"cli": "agy", "model": "m", "effort": "high"}}}),
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o640)

    def _validate(raw: dict) -> None:
        assert "dev" in raw["roles"]

    with caplog.at_level("WARNING", logger="devflow.config_io"):
        update_config_yaml(
            cfg_path,
            lambda raw: raw["roles"].__setitem__("dev", {"cli": "codex", "model": "m2", "effort": "high"}),
            section_validate=_validate,
        )

    assert "dev" in yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["roles"]
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640
    assert any("skipping full load_config" in rec.message.lower() for rec in caplog.records)
