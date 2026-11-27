"""Offline coverage for generic registry, workflows and deploy drivers."""
from pathlib import Path
import tempfile
import yaml

from devflow.config import load_config
from devflow.deploy import run_post_merge_deploy
from devflow.project_admin import delete_bot_config, save_bot_config
from devflow.workflows import default_workflows, validate_workflow_payload

def test_builtin_workflows_and_validation():
    builtins = default_workflows()
    assert {"standard_delivery", "quick_fix", "readonly_audit"} <= set(builtins)
    validate_workflow_payload("custom", {"steps": [{"id": "x", "kind": "agent_readonly", "bot_id": "security"}]}, {"security"})
    for payload in ({"steps": [{"id": "x", "kind": "bad"}]}, {"steps": [{"id": "x", "kind": "agent_code", "bot_id": "missing"}]}):
        try:
            validate_workflow_payload("custom", payload, {"security"})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid workflow accepted")

def test_bot_config_round_trip_and_delete_guard(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"roles": {"supervisor": {"cli": "agy", "model": "m", "effort": "high"}}, "feishu": {"bots": {}}}), encoding="utf-8")
    save_bot_config(cfg, "security_bot", {"cli": "codex", "model": "m", "effort": "medium", "mode": "read_only"})
    assert "security_bot" in yaml.safe_load(cfg.read_text())["roles"]
    try:
        delete_bot_config(cfg, "supervisor")
    except ValueError:
        pass
    else:
        raise AssertionError("supervisor deletion accepted")
    assert delete_bot_config(cfg, "security_bot") is True

def test_command_driver_substitutes_sha_and_branch(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    raw = {"data_dir": str(tmp_path), "feishu": {"chat_id": "c", "owner_open_id": "o", "bots": {}}, "roles": {}, "projects": {"p": {"repository": "a/b", "deploy": {"type": "command", "commands": [["touch", "{short_sha}-{branch}"]]}}}}
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(cfg_path)
    summary = run_post_merge_deploy(cfg, cfg.projects["p"], tmp_path, "abcdef0123456789")
    assert "abcdef01-main" in summary
