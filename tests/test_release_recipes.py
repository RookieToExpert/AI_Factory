"""Comprehensive offline unit tests for project release recipes and task-level release plans."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import yaml

import pytest

from devflow.config import GitHubIssuesConfig, ProjectConfig, load_config
from devflow.deploy import (
    ReleaseExecutionError,
    run_github_workflow_release,
    run_post_deploy_checks,
    run_post_merge_deploy,
)
from devflow.git_ops import TestReport
from devflow.github_issues import IssueResyncConflictError, IssueSyncRunner
from devflow.pipeline import Orchestrator, extract_preset, extract_tier
from devflow.project_admin import save_project
from devflow.release import (
    extract_release_instruction,
    get_project_release_config,
    resolve_effective_release_plan,
    validate_release_plan,
)
from devflow.runners import ProcessRegistry
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from devflow.web import start_web_server
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan
from tests.test_web_console import _DummyRunner, _write_temp_config


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _make_release_cfg(tmp_path: Path, release_dict: dict, *, require_approval: bool = True):
    base = _make_cfg(tmp_path)
    proj = ProjectConfig(
        id="app",
        label="Demo App",
        aliases=("app", "demo"),
        repository="owner/app",
        default_branch="main",
        stack="Python",
        description="demo app",
        test_commands=(("pytest",),),
        release=release_dict,
        has_explicit_release=True,
        github_issues=GitHubIssuesConfig(enabled=True, labels=("devflow",), comment_on_issue=False),
    )
    return replace(
        base,
        pipeline=replace(base.pipeline, require_plan_approval=require_approval),
        projects={"app": proj},
    )


def _sample_recipes() -> dict:
    return {
        "default": "merge_only",
        "recipes": {
            "merge_only": {
                "type": "none",
                "description": "仅合并代码，不执行远端发布",
            },
            "deploy_staging": {
                "type": "command",
                "description": "部署到测试环境",
                "commands": [["echo", "deploy-{short_sha}"]],
                "inputs": {
                    "env": {"type": "enum", "enum": ["staging", "canary"], "default": "staging"},
                    "retries": {"type": "int", "default": 1},
                },
            },
            "github_release": {
                "type": "github_workflow",
                "description": "触发 release.yml 构建多平台安装包",
                "workflow": "release.yml",
                "sha_input": "sha",
                "irreversible": True,
                "inputs": {
                    "version": {
                        "type": "string",
                        "required": True,
                        "pattern": r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$",
                        "description": "语义化版本号",
                    },
                    "prerelease": {
                        "type": "bool",
                        "default": False,
                        "description": "是否预发布",
                    },
                },
                "verify": {
                    "tag_template": "v{version}",
                    "release_assets": ["*macos*.dmg", "*windows*.exe"],
                },
            },
        },
    }


def _plan_with_release(project_id: str, release_plan: dict, title: str = "Implement feature") -> dict:
    return {
        **_ok_plan(project_id),
        "title": title,
        "release_plan": release_plan,
    }


# ----------------------------------------------------------------------
# 1. Backward compatibility & config.example.yaml
# ----------------------------------------------------------------------
def test_legacy_deploy_maps_to_legacy_recipe_and_preserves_4_arg_call_and_error_behavior(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]
    assert proj.has_explicit_release is False
    rel_cfg = get_project_release_config(proj)
    assert rel_cfg.is_legacy is True
    assert rel_cfg.default == "legacy"
    assert rel_cfg.default_recipe.type == "rayctl_ssh"

    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _ok_plan("rayctl"),  # Old mock plan without release_plan
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "release_note": "v1", "risk_check": "ok", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-legacy"
    wt.mkdir()

    recorded_calls: list[tuple] = []

    def _fake_deploy(*args, **kwargs):
        recorded_calls.append((args, kwargs))
        if len(recorded_calls) == 1:
            raise RuntimeError("ssh temporary error")
        return "deployed ok"

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/legacy", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(7, "https://github.com/x/y/pull/7")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged123456") as m_merge,
        patch("devflow.pipeline.run_post_merge_deploy", side_effect=_fake_deploy),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("lg-1", "rayctl fix cli"))
        orch.handle_incoming(_msg("lg-2", "go", root_id="lg-1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="lg-1", parent_id=None)
        assert task is not None
        # Legacy deploy failure preserves NEEDS_USER(RELEASING) and persists merged_sha
        assert task.status == "NEEDS_USER"
        assert task.paused_stage == "RELEASING"
        assert task.merged_sha == "merged123456"
        assert len(recorded_calls) == 1
        assert len(recorded_calls[0][0]) == 4 and recorded_calls[0][1] == {}

        # Retrying legacy post-merge failure only re-runs deploy (never re-merges)
        orch.handle_incoming(_msg("lg-3", "retry", root_id="lg-1"))
        done_task = store.get_task(task.id)
        assert done_task is not None and done_task.status == "DONE"
        assert m_merge.call_count == 1
        assert len(recorded_calls) == 2
        assert len(recorded_calls[1][0]) == 4 and recorded_calls[1][1] == {}


def test_config_example_yaml_loads_three_desensitized_recipes():
    example_path = Path(__file__).parents[1] / "config.example.yaml"
    cfg = load_config(example_path)
    proj = cfg.projects["ai_factory"]
    assert proj.has_explicit_release is True
    rel_cfg = get_project_release_config(proj)
    assert rel_cfg.default == "merge_only"
    assert {"merge_only", "deploy_remote", "github_release"}.issubset(set(rel_cfg.recipes.keys()))
    assert rel_cfg.recipes["merge_only"].type == "none"
    assert rel_cfg.recipes["deploy_remote"].type == "ssh_artifact"
    assert rel_cfg.recipes["github_release"].type == "github_workflow"
    assert rel_cfg.recipes["github_release"].irreversible is True


# ----------------------------------------------------------------------
# 2. Config persistence & priority (save_project)
# ----------------------------------------------------------------------
def test_save_project_release_priority_preservation_and_validation(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    recipes = _sample_recipes()

    # Submit both `release` and `deploy`: `release` wins and `deploy` is not written to YAML
    saved = save_project(
        cfg_path,
        "demo",
        {
            "label": "Demo",
            "repository": "owner/demo",
            "aliases": ["demo"],
            "test_commands": [["pytest"]],
            "release": recipes,
            "deploy": {"type": "command", "commands": [["echo", "ignored"]]},
        },
    )
    assert saved["has_explicit_release"] is True
    assert saved["release"]["default"] == "merge_only"
    raw_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "release" in raw_disk["projects"]["demo"]
    assert "deploy" not in raw_disk["projects"]["demo"]

    # Legacy form/caller submits ONLY `deploy` -> existing `release.recipes` MUST be preserved
    saved2 = save_project(
        cfg_path,
        "demo",
        {
            "label": "Demo Updated",
            "repository": "owner/demo",
            "aliases": ["demo"],
            "test_commands": [["pytest"]],
            "deploy": {"type": "none"},
        },
    )
    assert saved2["label"] == "Demo Updated"
    assert saved2["has_explicit_release"] is True
    assert set(saved2["release"]["recipes"].keys()) == {"merge_only", "deploy_staging", "github_release"}
    raw_disk2 = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "release" in raw_disk2["projects"]["demo"]
    assert "deploy" not in raw_disk2["projects"]["demo"]
    reloaded = load_config(cfg_path)
    assert reloaded.projects["demo"].has_explicit_release is True
    assert "github_release" in reloaded.projects["demo"].release["recipes"]

    # Invalid release configs are rejected
    with pytest.raises(ValueError, match="release.default"):
        save_project(cfg_path, "bad1", {"repository": "owner/bad", "release": {"default": "missing", "recipes": {"a": {"type": "none"}}}})
    with pytest.raises(ValueError, match="unsupported type"):
        save_project(cfg_path, "bad2", {"repository": "owner/bad", "release": {"default": "a", "recipes": {"a": {"type": "ftp"}}}})
    with pytest.raises(ValueError, match="workflow"):
        save_project(cfg_path, "bad3", {"repository": "owner/bad", "release": {"default": "a", "recipes": {"a": {"type": "github_workflow"}}}})
    with pytest.raises(ValueError, match="invalid regex"):
        save_project(
            cfg_path,
            "bad4",
            {
                "repository": "owner/bad",
                "release": {
                    "default": "a",
                    "recipes": {"a": {"type": "none", "inputs": {"v": {"type": "string", "pattern": "[unclosed"}}}},
                },
            },
        )
    with pytest.raises(ValueError, match="default is invalid"):
        save_project(
            cfg_path,
            "bad5",
            {
                "repository": "owner/bad",
                "release": {
                    "default": "a",
                    "recipes": {"a": {"type": "none", "inputs": {"n": {"type": "int", "default": "not-an-int"}}}},
                },
            },
        )


# ----------------------------------------------------------------------
# 3. Three-entry release instruction extraction & fenced code skipping
# ----------------------------------------------------------------------
def test_release_instruction_extraction_across_feishu_issue_and_web(tmp_path: Path):
    # Skip fenced ``` and ~~~ blocks in GitHub Issues
    issue_body = (
        "修复打包路径问题。\n\n"
        "```yaml\n"
        "发布：不要误识别代码块里的示例\n"
        "## Release\n"
        "fake release inside backticks\n"
        "```\n\n"
        "~~~\n"
        "Release: fake inside tildes\n"
        "~~~\n\n"
        "## 发布\n"
        "使用 github_release 打 2.1.0 正式版\n"
    )
    extracted = extract_release_instruction(issue_body)
    assert extracted == "使用 github_release 打 2.1.0 正式版"
    assert "不要误识别" not in extracted
    assert "fake" not in extracted

    # extract_preset / extract_tier semantics remain unchanged
    preset, cleaned = extract_preset("#heavy app 修复登录\n发布：只合并")
    assert preset == "heavy"
    assert "\n" not in cleaned
    tier, cleaned2 = extract_tier("#L app 修复登录\n发布：只合并")
    assert tier == "L"
    assert "\n" not in cleaned2

    # Feishu multi-line message extracts tasks.release_text BEFORE extract_preset
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _plan_with_release("app", {
            "recipe": "github_release",
            "trigger": "manual",
            "params": [{"key": "version", "value": "1.9.0"}, {"key": "prerelease", "value": "false"}],
            "source_text": "使用 github_release 打 1.9.0",
            "confidence": "high",
        }),
        _plan_with_release("app", {
            "recipe": "github_release",
            "trigger": "manual",
            "params": [{"key": "version", "value": "2.1.0"}],
            "source_text": "使用 github_release 打 2.1.0 正式版",
            "confidence": "high",
        }),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/app"):
        orch.handle_incoming(_msg("f-rel-1", "#fast app 修复导出\n发布：使用 github_release 打 1.9.0"))
        feishu_task = store.find_by_thread_or_root(thread_id=None, root_id="f-rel-1", parent_id=None)
        assert feishu_task is not None
        assert feishu_task.preset == "fast"
        assert feishu_task.release_text == "使用 github_release 打 1.9.0"
        assert feishu_task.status == "AWAITING_GO"
        assert feishu_task.plan["release_plan"]["params"] == {"version": "1.9.0", "prerelease": False}

        # GitHub Issue entry extracts release_text (skipping code fences)
        syncer = IssueSyncRunner(
            orch,
            fetcher=lambda _c, _p: [{
                "number": 42,
                "title": "Fix export",
                "body": issue_body,
                "labels": [{"name": "devflow"}],
                "author": {"login": "owner"},
                "url": "https://github.com/owner/app/issues/42",
                "state": "OPEN",
            }],
        )
        res = syncer.sync_project("app", async_plan=False)
        assert res["created"] == 1
        issue_task = store.get_task(res["created_tasks"][0]["task_id"])
        assert issue_task is not None
        assert issue_task.release_text == "使用 github_release 打 2.1.0 正式版"

    # Web POST /api/tasks extracts release_text
    cfg_path, web_cfg = _write_temp_config(tmp_path / "web")
    web_pid = next(iter(web_cfg.projects.keys()))
    web_orch = Orchestrator(web_cfg, TaskStore(web_cfg.db_path), FakeNotifier(web_cfg.feishu), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(web_orch, ScheduleRunner(web_orch), host="127.0.0.1", port=0)
    try:
        req = Request(
            handle.url + "/api/tasks",
            data=json.dumps({
                "project_id": web_pid,
                "request_text": "新增状态展示",
                "release_text": "使用 merge_only，这次不发了",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 202
            root_id = json.loads(resp.read().decode())["root_message_id"]
        deadline = time.time() + 5
        web_task = None
        while time.time() < deadline:
            web_task = web_orch.store.find_by_thread_or_root(thread_id=None, root_id=root_id, parent_id=None)
            if web_task is not None:
                break
            time.sleep(0.05)
        assert web_task is not None
        assert web_task.release_text == "使用 merge_only，这次不发了"
    finally:
        handle.stop()


# ----------------------------------------------------------------------
# 4. Deterministic release_plan validation, confidence=low, irreversible, revision, pre-upgrade fallback
# ----------------------------------------------------------------------
def test_validate_release_plan_rules_and_plan_stage_pauses(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    proj = cfg.projects["app"]

    # Missing required param
    v = validate_release_plan(proj, {"recipe": "github_release", "trigger": "manual", "params": [], "confidence": "high"})
    assert not v.ok and "version" in v.question

    # Invalid regex
    v = validate_release_plan(proj, {"recipe": "github_release", "trigger": "manual", "params": [{"key": "version", "value": "bad_ver"}], "confidence": "high"})
    assert not v.ok and "格式" in v.question

    # Invalid bool / enum / int
    v = validate_release_plan(proj, {"recipe": "github_release", "trigger": "manual", "params": [{"key": "version", "value": "1.2.3"}, {"key": "prerelease", "value": "maybe"}], "confidence": "high"})
    assert not v.ok and "布尔值" in v.question
    v = validate_release_plan(proj, {"recipe": "deploy_staging", "trigger": "after_merge", "params": [{"key": "env", "value": "prod"}], "confidence": "high"})
    assert not v.ok and "枚举" in v.question
    v = validate_release_plan(proj, {"recipe": "deploy_staging", "trigger": "after_merge", "params": [{"key": "retries", "value": "abc"}], "confidence": "high"})
    assert not v.ok and "整数" in v.question

    # Undeclared extra parameter
    v = validate_release_plan(proj, {"recipe": "deploy_staging", "trigger": "after_merge", "params": [{"key": "extra_hack", "value": "1"}], "confidence": "high"})
    assert not v.ok and "extra_hack" in v.question

    # Unknown / uncovered recipe suggests creating a separate task
    v = validate_release_plan(proj, {"recipe": "npm_publish", "trigger": "manual", "params": [], "confidence": "high"})
    assert not v.ok and "单独新建一个任务" in v.question and "只合并" in v.question

    # confidence="low" forces NEEDS_USER without guessing
    v = validate_release_plan(proj, {"recipe": "github_release", "trigger": "manual", "params": [{"key": "version", "value": "1.0.0"}], "confidence": "low"})
    assert not v.ok and v.reason == "low_confidence"

    # irreversible=True defaults to manual even if LLM returned after_merge
    v = validate_release_plan(proj, {"recipe": "github_release", "trigger": "after_merge", "params": [{"key": "version", "value": "1.0.0"}], "confidence": "high"})
    assert v.ok and v.forced_manual is True
    assert v.release_plan["trigger"] == "manual"
    assert v.release_plan["params"] == {"version": "1.0.0", "prerelease": False}

    # Explicit allow_after_merge=True allows after_merge on irreversible recipe
    allow_recipes = json.loads(json.dumps(_sample_recipes()))
    allow_recipes["recipes"]["github_release"]["allow_after_merge"] = True
    proj_allow = ProjectConfig(
        id="app", label="App", aliases=("app",), repository="owner/app", default_branch="main",
        stack="Python", description="", test_commands=(), release=allow_recipes, has_explicit_release=True,
    )
    v2 = validate_release_plan(proj_allow, {"recipe": "github_release", "trigger": "after_merge", "params": [{"key": "version", "value": "1.0.0"}], "confidence": "high"})
    assert v2.ok and v2.forced_manual is False and v2.release_plan["trigger"] == "after_merge"

    # End-to-end plan stage: confidence=low pauses -> reply "这次不发了" revises to trigger=none
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _plan_with_release("app", {"recipe": "github_release", "trigger": "manual", "params": [], "source_text": "发个版", "confidence": "low"}),
        _plan_with_release("app", {"recipe": "merge_only", "trigger": "none", "params": [], "source_text": "这次不发了", "confidence": "high"}),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/app"):
        orch.handle_incoming(_msg("v-1", "app 修复样式\n发布：发个版"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="v-1", parent_id=None)
        assert task is not None and task.status == "NEEDS_USER" and task.paused_stage == "PLANNING"

        orch.handle_incoming(_msg("v-2", "这次不发了", root_id="v-1"))
        task2 = store.get_task(task.id)
        assert task2 is not None and task2.status == "AWAITING_GO"
        assert task2.plan["release_plan"]["trigger"] == "none"
        plan_md = (cfg.logs_dir / task2.id / "plan.md").read_text(encoding="utf-8")
        assert "发布计划" in plan_md and "none" in plan_md


def test_pre_upgrade_task_without_release_plan_falls_back_to_project_default(tmp_path: Path):
    recipes = _sample_recipes()
    recipes["default"] = "deploy_staging"
    cfg = _make_release_cfg(tmp_path, recipes)
    proj = cfg.projects["app"]

    # Old plan_json created before upgrade has no `release_plan` key
    legacy_plan = _ok_plan("app")
    assert "release_plan" not in legacy_plan
    resolved = resolve_effective_release_plan(proj, legacy_plan)
    assert resolved["recipe"] == "deploy_staging"
    assert resolved["trigger"] == "after_merge"
    assert resolved["params"] == {"env": "staging", "retries": 1}

    # Execute RELEASING directly on a pre-upgrade task
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        {"status": "ok", "project_kind": "library", "acceptance_checks": ["pytest ok"], "blocking_issues": [], "release_note": "ok", "risk_check": "ok", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-pre"
    wt.mkdir()
    task = store.create_task(chat_id="c1", root_message_id="pre-1", thread_id="pre-1", project_id="app", request_text="pre-upgrade", preset=None)
    store.update_task(
        task.id,
        status="RELEASING",
        plan_json=json.dumps(legacy_plan, ensure_ascii=False),
        branch_name="devflow/pre",
        worktree_path=str(wt),
        base_sha="base0",
        head_sha="head0",
        pr_number=9,
        pr_url="https://github.com/owner/app/pull/9",
    )

    called_recipes: list[dict] = []
    with (
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, None, None)),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged999"),
        patch("devflow.pipeline.remove_worktree"),
        patch("devflow.pipeline.run_post_merge_deploy", side_effect=lambda *a, **kw: (called_recipes.append(kw), "deployed staging")[1]),
    ):
        final = orch.run_delivery_stages(task.id, start_stage="RELEASING")
        assert final.status == "DONE"
        assert final.merged_sha == "merged999"
        assert len(called_recipes) == 1
        assert called_recipes[0]["recipe"]["type"] == "command"
        assert called_recipes[0]["params"] == {"env": "staging", "retries": 1}


# ----------------------------------------------------------------------
# 5. github_workflow driver tests (100% offline mocked gh)
# ----------------------------------------------------------------------
def test_github_workflow_success_verify_assets_and_artifacts(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    proj = cfg.projects["app"]
    recipe = {
        "type": "github_workflow",
        "workflow": "release.yml",
        "sha_input": "sha",
        "timeout_sec": 300,
        "poll_interval_sec": 5,
        "verify": {
            "tag_template": "v{version}",
            "release_assets": ["*macos*.dmg", "*windows*.exe"],
            "artifacts": ["checksums-*.txt"],
        },
    }
    calls: list[list[str]] = []
    now_box = [0.0]

    def _clock():
        return now_box[0]

    def _sleep(s):
        now_box[0] += s

    list_count = [0]
    view_count = [0]

    def _fake_run(argv, **kwargs):
        assert kwargs.get("shell") is False
        calls.append(list(argv))
        if argv[:3] == ["gh", "run", "list"]:
            list_count[0] += 1
            if list_count[0] == 1:
                return _proc(json.dumps([{"databaseId": 100, "headSha": "oldsha", "status": "completed", "conclusion": "success", "url": "https://github.com/owner/app/actions/runs/100"}]))
            return _proc(json.dumps([
                {"databaseId": 101, "headSha": "different-branch-tip", "status": "in_progress", "conclusion": None, "url": "https://github.com/owner/app/actions/runs/101"},
                {"databaseId": 100, "headSha": "oldsha", "status": "completed", "conclusion": "success", "url": "https://github.com/owner/app/actions/runs/100"},
            ]))
        if argv[:3] == ["gh", "workflow", "run"]:
            return _proc("")
        if argv[:3] == ["gh", "run", "view"]:
            # Ensure unsupported `artifacts` field is NEVER passed to `gh run view --json`
            if "--json" in argv:
                fields = argv[argv.index("--json") + 1]
                assert "artifacts" not in fields
            view_count[0] += 1
            if view_count[0] == 1:
                return _proc(json.dumps({"databaseId": 101, "status": "in_progress", "conclusion": None, "url": "https://github.com/owner/app/actions/runs/101", "headSha": "different-branch-tip"}))
            return _proc(json.dumps({"databaseId": 101, "status": "completed", "conclusion": "success", "url": "https://github.com/owner/app/actions/runs/101", "headSha": "different-branch-tip"}))
        if argv[:3] == ["gh", "release", "view"]:
            return _proc(json.dumps({
                "tagName": "v1.9.0",
                "url": "https://github.com/owner/app/releases/tag/v1.9.0",
                "isDraft": False,
                "isPrerelease": False,
                "assets": [{"name": "app-1.9.0-macos-arm64.dmg"}, {"name": "app-1.9.0-windows-x64.exe"}],
            }))
        if argv[:2] == ["gh", "api"] and "/artifacts" in argv[2]:
            return _proc(json.dumps({
                "artifacts": [
                    {"name": "checksums-expired.txt", "expired": True},
                    {"name": "checksums-v1.9.0.txt", "expired": False},
                ]
            }))
        raise AssertionError(f"Unexpected argv: {argv}")

    res = run_github_workflow_release(
        cfg, proj, recipe, "merged_sha_abc123",
        params={"version": "1.9.0", "prerelease": False},
        recipe_name="github_release",
        runner_fn=_fake_run,
        sleep_fn=_sleep,
        clock_fn=_clock,
    )
    assert res["ok"] is True
    assert res["run_id"] == 101
    assert res["release_tag"] == "v1.9.0"
    assert res["verify"]["passed"] is True
    assert len(res["verify"]["release_assets"]["matched"]) == 2
    assert res["verify"]["artifacts"]["matched"] == ["checksums-v1.9.0.txt"]

    dispatch_cmd = next(c for c in calls if c[:3] == ["gh", "workflow", "run"])
    assert "--ref" in dispatch_cmd and dispatch_cmd[dispatch_cmd.index("--ref") + 1] == "main"
    assert "sha=merged_sha_abc123" in dispatch_cmd
    assert "prerelease=false" in dispatch_cmd
    assert "version=1.9.0" in dispatch_cmd


def test_github_workflow_head_sha_mismatch_blocked_without_sha_input(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    proj = cfg.projects["app"]
    recipe = {"type": "github_workflow", "workflow": "release.yml", "timeout_sec": 60, "poll_interval_sec": 5}
    list_count = [0]

    def _fake_run(argv, **kwargs):
        if argv[:3] == ["gh", "run", "list"]:
            list_count[0] += 1
            if list_count[0] == 1:
                return _proc("[]")
            return _proc(json.dumps([{"databaseId": 202, "headSha": "other_newer_commit", "status": "queued", "conclusion": None, "url": "https://github.com/owner/app/actions/runs/202"}]))
        if argv[:3] == ["gh", "workflow", "run"]:
            return _proc("")
        raise AssertionError(f"Should have aborted before polling view: {argv}")

    with pytest.raises(ReleaseExecutionError, match="headSha") as exc_info:
        run_github_workflow_release(
            cfg, proj, recipe, "expected_merged_sha",
            runner_fn=_fake_run, sleep_fn=lambda _s: None, clock_fn=lambda: 0.0,
        )
    assert "sha_input" in str(exc_info.value)
    assert exc_info.value.result["run_id"] == 202


def test_github_workflow_failure_logs_timeout_and_missing_assets(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    proj = cfg.projects["app"]

    # (1) Run failure captures sanitized tail logs
    list_n = [0]
    def _fail_run(argv, **kwargs):
        if argv[:3] == ["gh", "run", "list"]:
            list_n[0] += 1
            return _proc("[]" if list_n[0] == 1 else json.dumps([{"databaseId": 301, "headSha": "sha1", "status": "completed", "conclusion": "failure", "url": "https://github.com/owner/app/actions/runs/301"}]))
        if argv[:3] == ["gh", "workflow", "run"]:
            return _proc("")
        if "--log-failed" in argv:
            lines = [f"step line {i}" for i in range(1, 20)] + ["ERROR: build failed with token=ghp_secret123456"]
            return _proc("\n".join(lines))
        raise AssertionError(argv)

    with pytest.raises(ReleaseExecutionError) as exc_fail:
        run_github_workflow_release(
            cfg, proj, {"workflow": "release.yml", "fail_log_lines": 5}, "sha1",
            runner_fn=_fail_run, sleep_fn=lambda _s: None, clock_fn=lambda: 0.0,
        )
    assert "ghp_secret123456" not in exc_fail.value.result["failed_log_tail"]
    assert "<redacted>" in exc_fail.value.result["failed_log_tail"]
    assert len(exc_fail.value.result["failed_log_tail"].splitlines()) == 5

    # (2) Polling timeout
    t_box = [0.0]
    list_n2 = [0]
    def _timeout_run(argv, **kwargs):
        if argv[:3] == ["gh", "run", "list"]:
            list_n2[0] += 1
            return _proc("[]" if list_n2[0] == 1 else json.dumps([{"databaseId": 302, "headSha": "sha1", "status": "in_progress", "url": "https://github.com/owner/app/actions/runs/302"}]))
        if argv[:3] == ["gh", "workflow", "run"]:
            return _proc("")
        if argv[:3] == ["gh", "run", "view"]:
            return _proc(json.dumps({"databaseId": 302, "status": "in_progress", "conclusion": None, "url": "https://github.com/owner/app/actions/runs/302", "headSha": "sha1"}))
        raise AssertionError(argv)

    def _advance(s):
        t_box[0] += max(s, 10.0)

    with pytest.raises(ReleaseExecutionError, match="超时"):
        run_github_workflow_release(
            cfg, proj, {"workflow": "release.yml", "timeout_sec": 20, "poll_interval_sec": 10}, "sha1",
            runner_fn=_timeout_run, sleep_fn=_advance, clock_fn=lambda: t_box[0],
        )

    # (3) Missing release asset
    list_n3 = [0]
    def _missing_asset_run(argv, **kwargs):
        if argv[:3] == ["gh", "run", "list"]:
            list_n3[0] += 1
            return _proc("[]" if list_n3[0] == 1 else json.dumps([{"databaseId": 303, "headSha": "sha1", "status": "completed", "conclusion": "success", "url": "https://github.com/owner/app/actions/runs/303"}]))
        if argv[:3] == ["gh", "workflow", "run"]:
            return _proc("")
        if argv[:3] == ["gh", "release", "view"]:
            return _proc(json.dumps({"tagName": "v1.0.0", "url": "https://github.com/owner/app/releases/tag/v1.0.0", "isDraft": False, "isPrerelease": False, "assets": [{"name": "app-macos.dmg"}]}))
        raise AssertionError(argv)

    with pytest.raises(ReleaseExecutionError, match=r"\*windows\*\.exe"):
        run_github_workflow_release(
            cfg, proj,
            {"workflow": "release.yml", "verify": {"tag_template": "v{version}", "release_assets": ["*macos*.dmg", "*windows*.exe"]}},
            "sha1",
            params={"version": "1.0.0"},
            runner_fn=_missing_asset_run, sleep_fn=lambda _s: None, clock_fn=lambda: 0.0,
        )


# ----------------------------------------------------------------------
# 6. Per-recipe health_checks & schedule_idle_reload strict isolation
# ----------------------------------------------------------------------
def test_recipe_post_deploy_checks_and_idle_reload_strictly_isolated(tmp_path: Path):
    default_marker = tmp_path / "default_hc.txt"
    alt_marker = tmp_path / "alt_hc.txt"
    release_cfg = {
        "default": "deploy_default",
        "recipes": {
            "deploy_default": {
                "type": "command",
                "commands": [[sys.executable, "-c", "print('default')"]],
                "health_checks": [{"cmd": [sys.executable, "-c", f"from pathlib import Path; Path({str(default_marker)!r}).write_text('default')"]}],
                "reload_when_idle_cmd": [sys.executable, "-c", "print('default-reload')"],
            },
            "merge_only": {
                "type": "none",
                "description": "只合并",
            },
            "deploy_alt": {
                "type": "command",
                "commands": [[sys.executable, "-c", "print('alt')"]],
                "health_checks": [{"cmd": [sys.executable, "-c", f"from pathlib import Path; Path({str(alt_marker)!r}).write_text('alt')"]}],
            },
        },
    }
    cfg = _make_release_cfg(tmp_path, release_cfg)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]), registry=ProcessRegistry())
    proj = cfg.projects["app"]
    repo_dir = cfg.repos_dir / "app"
    repo_dir.mkdir(parents=True, exist_ok=True)

    # (a) trigger="none" ("这次不发了") MUST NOT trigger default health_checks or schedule_idle_reload
    t1 = store.create_task(chat_id="c1", root_message_id="iso-1", thread_id="iso-1", project_id="app", request_text="r1", preset=None)
    with patch("devflow.pipeline.schedule_idle_reload") as m_reload:
        res1 = orch._handle_post_merge_transition(
            t1.id, proj, "sha_none_1", {"recipe": "deploy_default", "trigger": "none", "params": {}}
        )
        assert res1.status == "DONE"
        assert m_reload.call_count == 0
        assert not default_marker.exists()

    # (b) recipe="merge_only" (type="none") MUST NOT trigger default health_checks or schedule_idle_reload
    t2 = store.create_task(chat_id="c1", root_message_id="iso-2", thread_id="iso-2", project_id="app", request_text="r2", preset=None)
    with patch("devflow.pipeline.schedule_idle_reload") as m_reload:
        res2 = orch._handle_post_merge_transition(
            t2.id, proj, "sha_merge_only", {"recipe": "merge_only", "trigger": "after_merge", "params": {}}
        )
        assert res2.status == "DONE"
        assert m_reload.call_count == 0
        assert not default_marker.exists()

    # (c) non-default recipe `deploy_alt` executes ONLY its own health_checks and does NOT call default reload
    t3 = store.create_task(chat_id="c1", root_message_id="iso-3", thread_id="iso-3", project_id="app", request_text="r3", preset=None)
    with patch("devflow.pipeline.schedule_idle_reload") as m_reload:
        res3 = orch._handle_post_merge_transition(
            t3.id, proj, "sha_alt_1", {"recipe": "deploy_alt", "trigger": "after_merge", "params": {}}
        )
        assert res3.status == "DONE"
        assert m_reload.call_count == 0
        assert alt_marker.read_text() == "alt"
        assert not default_marker.exists()


# ----------------------------------------------------------------------
# 7. Manual AWAITING_RELEASE, RELEASE_FAILED, no resync, boot recovery, concurrent CAS dedup
# ----------------------------------------------------------------------
def test_manual_release_flow_failure_retry_no_resync_and_boot_recovery(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _plan_with_release("app", {
            "recipe": "github_release",
            "trigger": "after_merge",  # irreversible=True forces manual!
            "params": [{"key": "version", "value": "3.0.0"}],
            "source_text": "打 3.0.0",
            "confidence": "high",
        }),
        {"status": "ok", "summary": "r1", "changed_files": ["a.py"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "project_kind": "library", "acceptance_checks": ["pytest ok"], "blocking_issues": [], "release_note": "v3", "risk_check": "ok", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-manual"
    wt.mkdir()

    wf_attempts = [0]

    def _mock_wf(*args, **kwargs):
        wf_attempts[0] += 1
        if wf_attempts[0] == 1:
            raise ReleaseExecutionError(
                "GitHub Workflow failure",
                {"ok": False, "recipe": "github_release", "run_id": 501, "failed_log_tail": "boom"},
            )
        return {
            "ok": True,
            "driver": "github_workflow",
            "recipe": "github_release",
            "run_id": 502,
            "run_url": "https://github.com/owner/app/actions/runs/502",
            "release_tag": "v3.0.0",
            "release_url": "https://github.com/owner/app/releases/tag/v3.0.0",
            "verify": {"passed": True},
            "summary": "workflow v3.0.0 succeeded",
        }

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/app"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/m1", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(12, "https://github.com/owner/app/pull/12")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged_sha_300"),
        patch("devflow.pipeline.remove_worktree"),
        patch("devflow.pipeline.run_github_workflow_release", side_effect=_mock_wf),
    ):
        orch.handle_incoming(_msg("m-1", "app 新版本\n发布：打 3.0.0"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m-1", parent_id=None)
        assert task is not None and task.status == "AWAITING_GO"
        assert task.plan["release_plan"]["trigger"] == "manual"
        # Attach issue_number to test resync block after merge
        store.update_task(task.id, issue_number=88, issue_url="https://github.com/owner/app/issues/88")

        orch.handle_incoming(_msg("m-2", "go", root_id="m-1"))
        after_merge = store.get_task(task.id)
        assert after_merge is not None
        assert after_merge.status == "AWAITING_RELEASE"
        assert after_merge.merged_sha == "merged_sha_300"
        assert wf_attempts[0] == 0
        # merge_lock MUST be released after entering AWAITING_RELEASE
        assert orch._merge_lock("app").acquire(blocking=False)
        orch._merge_lock("app").release()

        # First `release` fails -> RELEASE_FAILED (no rollback, no issue resync)
        orch.handle_incoming(_msg("m-3", "release", root_id="m-1"))
        failed = store.get_task(task.id)
        assert failed is not None
        assert failed.status == "RELEASE_FAILED"
        assert failed.merged_sha == "merged_sha_300"
        assert failed.release_status == "failed"
        assert failed.release_result["failed_log_tail"] == "boom"
        assert store.can_resync_issue("app", 88) is False
        resync_ids, _ = store.resyncable_issue_snapshot("app")
        assert task.id not in resync_ids
        syncer = IssueSyncRunner(orch)
        with pytest.raises(IssueResyncConflictError):
            syncer.resync_issue("app", 88, async_plan=False)

        # Second `release` retries in-place (intercepted BEFORE TERMINAL_STATES reopen) -> DONE
        before_runner_calls = len(runner.calls)
        orch.handle_incoming(_msg("m-4", "release", root_id="m-1"))
        done = store.get_task(task.id)
        assert done is not None and done.status == "DONE"
        assert done.release_status == "succeeded"
        assert done.release_result["run_id"] == 502
        assert len(runner.calls) == before_runner_calls  # Did NOT reopen planning

    # Boot crash recovery: RELEASING with merged_sha recovers to RELEASE_FAILED (not NEEDS_USER)
    crash_t = store.create_task(chat_id="c1", root_message_id="cr-1", thread_id="cr-1", project_id="app", request_text="crash", preset=None)
    store.update_task(crash_t.id, status="RELEASING", merged_sha="abc12345", release_status="running")
    recovered = store.recover_interrupted_on_boot()
    assert len(recovered) == 1
    assert recovered[0].id == crash_t.id
    assert recovered[0].status == "RELEASE_FAILED"


def test_concurrent_release_requests_trigger_workflow_only_once(tmp_path: Path):
    cfg = _make_release_cfg(tmp_path, _sample_recipes())
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]), registry=ProcessRegistry())
    task = store.create_task(chat_id="c1", root_message_id="conc-1", thread_id="conc-1", project_id="app", request_text="conc", preset=None)
    store.update_task(
        task.id,
        status="AWAITING_RELEASE",
        merged_sha="merged_conc_sha",
        plan_json=json.dumps(_plan_with_release("app", {"recipe": "github_release", "trigger": "manual", "params": {"version": "1.0.0"}, "confidence": "high"})),
    )

    dispatch_count = [0]
    count_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def _slow_wf(*args, **kwargs):
        with count_lock:
            dispatch_count[0] += 1
        time.sleep(0.15)
        return {"ok": True, "driver": "github_workflow", "recipe": "github_release", "run_id": 999, "summary": "done"}

    def _worker(idx: int):
        barrier.wait(timeout=5)
        orch.handle_incoming(_msg(f"conc-rel-{idx}", "release", root_id="conc-1"))

    with patch("devflow.pipeline.run_github_workflow_release", side_effect=_slow_wf):
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)

    assert dispatch_count[0] == 1
    final = store.get_task(task.id)
    assert final is not None and final.status == "DONE"


# ----------------------------------------------------------------------
# 8. Web API endpoints (projects release, board, history filter, actions, token analytics)
# ----------------------------------------------------------------------
def test_web_api_release_recipes_board_history_actions_and_token_analytics(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "demo",
        {
            "label": "Demo",
            "repository": "owner/demo",
            "aliases": ["demo"],
            "test_commands": [["pytest"]],
            "release": _sample_recipes(),
        },
    )
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_DummyRunner(), registry=ProcessRegistry())

    t_await = store.create_task(chat_id="c1", root_message_id="w-1", thread_id="w-1", project_id="demo", request_text="manual rel", preset=None)
    store.update_task(
        t_await.id,
        status="AWAITING_RELEASE",
        merged_sha="sha_w1",
        release_status="awaiting",
        plan_json=json.dumps(_plan_with_release("demo", {"recipe": "github_release", "trigger": "manual", "params": {"version": "1.2.0"}, "confidence": "high"})),
    )

    t_fail = store.create_task(chat_id="c1", root_message_id="w-2", thread_id="w-2", project_id="demo", request_text="failed rel", preset=None)
    store.update_task(
        t_fail.id,
        status="RELEASE_FAILED",
        merged_sha="sha_w2",
        release_status="failed",
        error_message="asset missing",
        release_result_json=json.dumps({"ok": False, "recipe": "github_release", "verify": {"passed": False, "errors": ["missing exe"]}, "error": "asset missing"}),
    )
    store.record_token_usage(
        task_id=t_fail.id, project_id="demo", stage="plan", step_label="plan", cli="agy", model="m1", effort="high",
        input_tokens=100, uncached_input_tokens=100, cached_input_tokens=0, cache_write_tokens=0,
        output_tokens=50, reasoning_tokens=0, total_tokens=150, non_cached_tokens=150,
        duration_sec=1.0, status="ok", log_file="001-plan-agy.live.log",
    )

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        with urlopen(handle.url + "/api/projects", timeout=5) as resp:
            projects = json.loads(resp.read().decode())
        demo = next(p for p in projects if p["id"] == "demo")
        assert demo["has_explicit_release"] is True
        assert demo["release"]["default"] == "merge_only"
        assert "github_release" in demo["release"]["recipes"]

        with urlopen(handle.url + "/api/board", timeout=5) as resp:
            board = json.loads(resp.read().decode())
        assert board["attention_tasks"] == 1
        assert any(t["id"] == t_await.id and t["status"] == "AWAITING_RELEASE" for t in board["active_items"])
        assert any(t["id"] == t_fail.id and t["status"] == "RELEASE_FAILED" for t in board["recent_terminal"])

        with urlopen(handle.url + "/api/tasks?scope=terminal&status=RELEASE_FAILED&paged=1", timeout=5) as resp:
            hist = json.loads(resp.read().decode())
        assert hist["total"] == 1 and hist["items"][0]["id"] == t_fail.id

        with urlopen(handle.url + "/api/metrics/tokens", timeout=5) as resp:
            tok = json.loads(resp.read().decode())
        top = next(x for x in tok["top_tasks"] if x["task_id"] == t_fail.id)
        assert top["release_recipe"] == "github_release"
        assert top["release_status"] == "failed"
        assert top["release_verify_passed"] is False

        # Action `skip_release` archives AWAITING_RELEASE -> DONE
        req = Request(
            handle.url + f"/api/tasks/{t_await.id}/action",
            data=json.dumps({"action": "skip_release"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 202
        deadline = time.time() + 5
        while time.time() < deadline:
            cur = store.get_task(t_await.id)
            if cur and cur.status == "DONE":
                break
            time.sleep(0.05)
        assert store.get_task(t_await.id).status == "DONE"
        assert store.get_task(t_await.id).release_status == "skipped"
    finally:
        handle.stop()


def test_local_command_driver_locks_merged_sha_via_detached_worktree_when_head_moved(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()
    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "ver.txt").write_text("v1", encoding="utf-8")
    git("add", "ver.txt")
    git("commit", "-m", "v1")
    sha1 = git("rev-parse", "HEAD")

    (repo / "ver.txt").write_text("v2", encoding="utf-8")
    git("add", "ver.txt")
    git("commit", "-m", "v2")
    sha2 = git("rev-parse", "HEAD")
    assert sha1 != sha2

    observed = tmp_path / "observed.txt"
    recipe = {
        "type": "command",
        "commands": [[sys.executable, "-c", f"from pathlib import Path; Path({str(observed)!r}).write_text(Path('ver.txt').read_text())"]],
    }
    cfg = _make_release_cfg(tmp_path, {"default": "cmd", "recipes": {"cmd": recipe}})
    proj = cfg.projects["app"]
    run_post_merge_deploy(cfg, proj, repo, sha1, recipe=recipe)
    assert observed.read_text() == "v1"
    # Temporary detached worktree was cleaned up and main repo stays on v2
    assert (repo / "ver.txt").read_text() == "v2"
    wt_list = git("worktree", "list", "--porcelain")
    assert "devflow-release-" not in wt_list


def test_save_project_clear_release_explicit_switch_and_conflict(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    recipes = _sample_recipes()

    saved = save_project(
        cfg_path,
        "demo",
        {
            "label": "Demo",
            "repository": "owner/demo",
            "aliases": ["demo"],
            "test_commands": [["pytest", "-k", "not slow"]],
            "release": recipes,
        },
    )
    assert saved["has_explicit_release"] is True
    before_bytes = cfg_path.read_bytes()

    # Conflict: clear_release=True together with non-empty release must raise ValueError and leave file unchanged
    with pytest.raises(ValueError, match="clear_release"):
        save_project(
            cfg_path,
            "demo",
            {
                "label": "Demo",
                "repository": "owner/demo",
                "aliases": ["demo"],
                "test_commands": [["pytest"]],
                "clear_release": True,
                "release": recipes,
                "deploy": {"type": "none"},
            },
        )
    assert cfg_path.read_bytes() == before_bytes

    # Explicit clear_release=True removes release and persists deploy cleanly
    cleared = save_project(
        cfg_path,
        "demo",
        {
            "label": "Demo Legacy",
            "repository": "owner/demo",
            "aliases": ["demo"],
            "test_commands": [["pytest", "-k", "not slow"]],
            "clear_release": True,
            "deploy": {"type": "command", "commands": [["echo", "legacy-deploy"]]},
        },
    )
    assert cleared["has_explicit_release"] is False
    assert cleared["deploy"] == {"type": "command", "commands": [["echo", "legacy-deploy"]]}
    raw_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "release" not in raw_disk["projects"]["demo"]
    assert raw_disk["projects"]["demo"]["deploy"] == {"type": "command", "commands": [["echo", "legacy-deploy"]]}
    reloaded = load_config(cfg_path)
    assert reloaded.projects["demo"].has_explicit_release is False
    assert reloaded.projects["demo"].deploy["type"] == "command"
    assert reloaded.projects["demo"].test_commands == (("pytest", "-k", "not slow"),)

    # Empty argv entry [] is rejected
    with pytest.raises(ValueError, match="test_commands"):
        save_project(
            cfg_path,
            "demo",
            {
                "label": "Demo",
                "repository": "owner/demo",
                "aliases": ["demo"],
                "test_commands": [[]],
                "deploy": {"type": "none"},
            },
        )

