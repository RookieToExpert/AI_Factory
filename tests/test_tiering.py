"""Offline unit tests for demand tiering (S/M/L), triage, post-dev escalation, and tier metrics."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import patch
import yaml

from devflow.config import (
    AppConfig,
    DEFAULT_ESCALATION_TEST_PATH_GLOBS,
    EscalationConfig,
    PipelineConfig,
    ProjectConfig,
    RoleConfig,
    TierOverrideConfig,
    load_config,
    resolve_tier_policy,
)
from devflow.export_static import export_static_snapshot, parse_snapshot_js
from devflow.git_ops import DiffStats, TestReport, get_diff_numstat, parse_diff_text_stats
from devflow.pipeline import (
    Orchestrator,
    extract_tier,
    extract_tier_command,
    match_high_risk_keywords,
    match_sensitive_paths,
)
from devflow.project_admin import save_project
from devflow.prompts import PLAN_REVIEW_SCHEMA, TRIAGE_SCHEMA, build_audit_prompt, build_triage_prompt
from devflow.runners import ProcessRegistry, RunResult
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from devflow.web import _tier_metrics, start_web_server
from tests.test_pipeline import FakeNotifier, _make_cfg, _msg, _ok_plan
from tests.test_web_console import _http_json, _write_temp_config


class _RecordingRunner:
    def __init__(self, outcomes: list[dict | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def run_structured(
        self,
        *,
        task_id,
        stage,
        role_cfg,
        prompt,
        schema,
        cwd,
        add_dirs=None,
        read_only=False,
        on_failover=None,
        resume_session_id=None,
        on_session_id=None,
        on_heartbeat=None,
        images=None,
    ):
        self.calls.append(
            {
                "task_id": task_id,
                "stage": stage,
                "role": role_cfg.role,
                "cli": role_cfg.cli,
                "model": role_cfg.model,
                "effort": role_cfg.effort,
                "prompt": prompt,
                "schema": schema,
                "cwd": cwd,
                "add_dirs": None if add_dirs is None else list(add_dirs),
                "read_only": read_only,
                "resume_session_id": resume_session_id,
            }
        )
        if on_session_id and not resume_session_id:
            on_session_id("sess-tier-1")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return RunResult(
            data=outcome,
            raw_output="{}",
            duration_sec=0.5,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=resume_session_id or "sess-tier-1",
        )


def _cfg_with_tiering(
    tmp_path: Path,
    *,
    triage: bool = True,
    plan_review: bool = False,
    include_triage_role: bool = True,
    include_plan_reviewer: bool = True,
    tiers: dict[str, TierOverrideConfig] | None = None,
    escalation: EscalationConfig | None = None,
    sensitive_paths: tuple[str, ...] = (),
    notify_mode: str = "concise",
) -> AppConfig:
    base = _make_cfg(tmp_path, notify_mode=notify_mode)
    roles = dict(base.roles)
    roles["supervisor"] = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 60)
    roles["dev"] = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 60)
    roles["audit"] = RoleConfig("audit", "codex", "gpt-6.2-sol", "high", 60)
    roles["release"] = RoleConfig("release", "codex", "gpt-6.1-terra", "medium", 60)
    if include_triage_role:
        roles["triage"] = RoleConfig("triage", "agy", "gemini-4-hydrogen-low", "low", 120)
    if include_plan_reviewer:
        roles["plan_reviewer"] = RoleConfig("plan_reviewer", "agy", "claude-opus-5-5-high", "high", 60)

    presets = {
        "heavy": {
            "supervisor": "xhigh",
            "plan_reviewer": "xhigh",
            "dev": "high",
            "audit": "high",
            "release": "high",
        },
        "fast": {
            "supervisor": "medium",
            "dev": "low",
            "audit": "medium",
            "release": "medium",
        },
    }
    projects = dict(base.projects)
    projects["rayctl"] = replace(projects["rayctl"], sensitive_paths=sensitive_paths)
    return replace(
        base,
        roles=roles,
        effort_presets=presets,
        projects=projects,
        pipeline=PipelineConfig(
            require_plan_approval=True,
            max_rework=2,
            merge_method="squash",
            plan_review=plan_review,
            triage=triage,
            tiers=dict(tiers or {}),
            escalation=escalation or EscalationConfig(),
        ),
    )


def _ok_dev(summary: str = "implemented") -> dict:
    return {
        "status": "ok",
        "summary": summary,
        "changed_files": ["cmd/node.go"],
        "tests_run": "go test ./...",
        "notes_for_reviewer": "",
        "question": "",
    }


def _ok_audit(summary: str = "LGTM") -> dict:
    return {
        "status": "approved",
        "summary": summary,
        "blocking_issues": [],
        "non_blocking_notes": [],
        "question": "",
    }


def _ok_release() -> dict:
    return {
        "status": "ok",
        "project_kind": "cli_tool",
        "acceptance_checks": ["ran cli --help"],
        "blocking_issues": [],
        "release_note": "done",
        "risk_check": "low",
        "question": "",
    }


def test_extract_tier_and_command_parsers():
    assert extract_tier("#S rayctl fix typo") == ("S", "rayctl fix typo")
    assert extract_tier("rayctl add flag #l") == ("L", "rayctl add flag")
    assert extract_tier("rayctl #m update copy") == ("M", "rayctl update copy")
    assert extract_tier("rayctl #security fix") == (None, "rayctl #security fix")

    assert extract_tier_command("升级 L") == ("L", "")
    assert extract_tier_command("升级M") == ("M", "")
    assert extract_tier_command("tier l") == ("L", "")
    assert extract_tier_command("tier: S 改小一点") == ("S", "改小一点")
    assert extract_tier_command("#L 补充鉴权校验") == ("L", "补充鉴权校验")
    assert extract_tier_command("tier_metrics 统计修复") == (None, "tier_metrics 统计修复")

    assert match_high_risk_keywords("Add Auth Token and DB Migration") == ["Token", "Migration"]
    assert match_sensitive_paths(
        ["auth/login.py", "src/migrations/001.sql", "README.md"],
        ["auth/*", "**/migrations/*.sql"],
    ) == ["auth/login.py", "src/migrations/001.sql"]


def test_manual_tier_tags_and_presets_override_keywords(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    # 1. #S overrides even high-risk keywords (explicit user intent) and skips triage model
    runner_s = _RecordingRunner([_ok_plan()])
    orch_s = Orchestrator(cfg, store, notifier, runner=runner_s, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_s.handle_incoming(_msg("m-s", "#S rayctl 更新 token 注释"))
    t_s = store.find_by_thread_or_root(thread_id=None, root_id="m-s", parent_id=None)
    assert t_s is not None
    assert t_s.tier == "S"
    assert [c["stage"] for c in runner_s.calls] == ["plan"]
    assert any("档位：S（" in p["text"] for p in notifier.posts)
    plan_md = (cfg.logs_dir / t_s.id / "plan.md").read_text(encoding="utf-8")
    assert "档位：S（" in plan_md

    # 2. #fast -> S
    runner_fast = _RecordingRunner([_ok_plan()])
    orch_fast = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner_fast, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_fast.handle_incoming(_msg("m-fast", "#fast rayctl fix typo"))
    t_fast = store.find_by_thread_or_root(thread_id=None, root_id="m-fast", parent_id=None)
    assert t_fast is not None and t_fast.tier == "S"
    assert [c["stage"] for c in runner_fast.calls] == ["plan"]

    # 3. #heavy -> L (and runs plan_review because L requires review)
    runner_heavy = _RecordingRunner([
        _ok_plan(),
        {"status": "approve", "summary": "ok", "issues": []},
    ])
    orch_heavy = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner_heavy, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_heavy.handle_incoming(_msg("m-heavy", "#heavy rayctl refactor core"))
    t_heavy = store.find_by_thread_or_root(thread_id=None, root_id="m-heavy", parent_id=None)
    assert t_heavy is not None and t_heavy.tier == "L"
    assert [c["stage"] for c in runner_heavy.calls] == ["plan", "plan-review"]


def test_keyword_hits_are_hints_model_verdict_wins(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    mirror = tmp_path / "repos/rayctl"
    mirror.mkdir(parents=True)
    (mirror / "cmd").mkdir()
    (mirror / "go.mod").write_text("module rayctl\n", encoding="utf-8")

    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "改动很小", "risk_flags": []},
        _ok_plan(),
        {"status": "approve", "summary": "ok", "issues": []},
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=mirror):
        orch.handle_incoming(_msg("m-kw", "rayctl 状态页显示 tokens 消耗"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-kw", parent_id=None)
    assert task is not None
    # Keyword "token" no longer forces L when the triage model gave a verdict.
    assert task.tier == "S"
    assert task.tier_source == "model"
    assert [c["stage"] for c in runner.calls] == ["triage", "plan"]
    triage_call = runner.calls[0]
    assert triage_call["role"] == "triage"
    assert triage_call["read_only"] is True
    assert triage_call["add_dirs"] is None
    assert triage_call["schema"] is TRIAGE_SCHEMA
    assert "cmd/" in triage_call["prompt"]
    assert "go.mod" in triage_call["prompt"]
    assert "关键词提示" in triage_call["prompt"]
    assert "tokens" in triage_call["prompt"]
    triaged = [e for e in store.list_events(task.id) if e["kind"] == "triaged"]
    assert triaged
    assert "关键词提示：token" in str(triaged[-1].get("payload_json"))


def test_keyword_hint_absent_when_no_hits(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([{"tier": "M", "reason": "常规", "risk_flags": []}, _ok_plan()])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-nokw", "rayctl add status flag"))
    assert "关键词提示" not in runner.calls[0]["prompt"]


def test_keyword_floor_still_applies_when_triage_fails(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([RuntimeError("triage boom"), _ok_plan(), {"status": "approve", "summary": "ok", "issues": []}])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-kw-fail", "rayctl 迁移数据库 schema"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="m-kw-fail", parent_id=None)
    assert task is not None and task.tier == "L" and task.tier_source == "rule"


def test_triage_disabled_uses_rules_and_default_M(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=False, plan_review=False)
    store = TaskStore(cfg.db_path)

    # Normal request -> default M, no triage runner call
    runner1 = _RecordingRunner([_ok_plan()])
    orch1 = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner1, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch1.handle_incoming(_msg("m-off-1", "rayctl add status flag"))
    t1 = store.find_by_thread_or_root(thread_id=None, root_id="m-off-1", parent_id=None)
    assert t1 is not None and t1.tier == "M"
    assert [c["stage"] for c in runner1.calls] == ["plan"]

    # High-risk keyword -> L, still no triage runner call
    runner2 = _RecordingRunner([_ok_plan()])
    orch2 = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner2, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch2.handle_incoming(_msg("m-off-2", "rayctl 迁移数据库 schema"))
    t2 = store.find_by_thread_or_root(thread_id=None, root_id="m-off-2", parent_id=None)
    assert t2 is not None and t2.tier == "L"
    assert [c["stage"] for c in runner2.calls] == ["plan"]


def test_triage_exception_falls_back_to_M_and_logs_triage_skipped(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        TimeoutError("triage timed out"),
        _ok_plan(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-err", "rayctl add flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-err", parent_id=None)
    assert task is not None
    assert task.tier == "M"
    assert task.status == "AWAITING_GO"
    assert [c["stage"] for c in runner.calls] == ["triage", "plan"]
    events = store.list_events(task.id)
    assert any(e["kind"] == "triage_skipped" for e in events)
    assert any(e["kind"] == "triaged" for e in events)


def test_replan_after_user_feedback_does_not_repeat_triage(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "小改文案", "risk_flags": []},
        _ok_plan(),
        {**_ok_plan(), "title": "Updated plan"},
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-replan", "rayctl tweak button label"))
        orch.handle_incoming(_msg("m-replan-2", "把文案改成英文", root_id="m-replan", mentioned=False))

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-replan", parent_id=None)
    assert task is not None and task.tier == "S"
    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "plan"]


def test_tier_S_overrides_supervisor_dev_audit_and_skips_plan_review(tmp_path: Path):
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        plan_review=True,  # even with global plan_review=True, S must skip plan_review
        tiers={
            "S": TierOverrideConfig(
                supervisor_model="gemini-4-neon-medium",
                plan_review=False,
                dev_effort="medium",
                audit_mode="diff_only",
            )
        },
    )
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "单行样式小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev(),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-s"
    wt.mkdir()
    small_diff = "diff --git a/cmd/node.go b/cmd/node.go\n+fmt.Println(1)\n"
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/s1", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", small_diff, "hash-s")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(10, "https://github.com/x/y/pull/10")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-s"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-tier-s", "rayctl fix typo"))
        orch.handle_incoming(_msg("m-tier-s-go", "go", root_id="m-tier-s", mentioned=False))

    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "dev-r1", "audit-r1", "release"]
    plan_call = runner.calls[1]
    dev_call = runner.calls[2]
    audit_call = runner.calls[3]
    assert plan_call["cli"] == "agy"
    assert plan_call["model"] == "gemini-4-neon-medium"
    assert dev_call["effort"] == "medium"
    assert "diff_only" in audit_call["prompt"]

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-tier-s", parent_id=None)
    assert task is not None and task.status == "DONE"
    outcomes = [e for e in store.list_events(task.id) if e["kind"] == "tier_outcome"]
    assert len(outcomes) == 1
    outcome_payload = json.loads(outcomes[0]["payload_json"])
    assert outcome_payload["tier"] == "S"
    assert outcome_payload["escalated"] is False
    assert outcome_payload["rework_count"] == 0
    assert "gemini-4-neon-medium" in outcome_payload["models"]


def test_tier_L_forces_plan_review_even_when_global_plan_review_false(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "L", "reason": "跨模块核心架构重构", "risk_flags": ["architecture"]},
        _ok_plan(),
        {"status": "approve", "summary": "方案完整", "issues": []},
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-tier-l", "rayctl redesign scheduler"))

    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "plan-review"]
    # L tier applies effort_preset=heavy
    assert runner.calls[1]["effort"] == "xhigh"
    assert runner.calls[2]["effort"] == "xhigh"
    assert runner.calls[2]["schema"] is PLAN_REVIEW_SCHEMA


def test_diff_threshold_escalation_to_L_runs_supplemental_review_and_full_audit(tmp_path: Path):
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        plan_review=False,
        escalation=EscalationConfig(max_files_S=2, max_lines_S=20, max_files_M=4, max_lines_M=50),
        notify_mode="verbose",
    )
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "看起来只是小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev("changed 5 files"),
        # Supplemental plan_review triggered on escalation S -> L (returns revise -> passed to audit!)
        {
            "status": "revise",
            "summary": "缺少错误恢复与锁保护检查",
            "issues": [
                {
                    "severity": "major",
                    "point": "并发写入未加锁",
                    "evidence": "cmd/store.go",
                    "suggestion": "核查锁粒度与事务一致性",
                }
            ],
        },
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-esc"
    wt.mkdir()
    big_stats = DiffStats(
        files=("a.go", "b.go", "c.go", "d.go", "e.go"),
        file_count=5,
        lines_added=60,
        lines_deleted=10,
    )
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/esc", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-esc", "diff --git a/a.go b/a.go\n+x\n", "hash-esc")),
        patch("devflow.pipeline.get_diff_numstat", return_value=big_stats),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(11, "https://github.com/x/y/pull/11")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-esc"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-esc", "rayctl tweak helper"))
        orch.handle_incoming(_msg("m-esc-go", "go", root_id="m-esc", mentioned=False))

    # Must NOT bounce back to plan; runs supplemental plan-review then audit in full mode
    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "dev-r1", "plan-review", "audit-r1", "release"]
    review_call = runner.calls[3]
    audit_call = runner.calls[4]
    assert "diff --git a/a.go b/a.go" in review_call["prompt"]
    assert "并发写入未加锁" in audit_call["prompt"]
    assert "diff_only" not in audit_call["prompt"]

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-esc", parent_id=None)
    assert task is not None
    assert task.tier == "L"
    assert task.status == "DONE"
    assert len(task.tier_history_list) == 2
    assert task.tier_history_list[0]["to"] == "S"
    assert task.tier_history_list[1]["from"] == "S" and task.tier_history_list[1]["to"] == "L"
    assert any(e["kind"] == "tier_escalated" for e in store.list_events(task.id))
    assert any("升档至 `L`" in p["text"] for p in notifier.posts)

    outcomes = [e for e in store.list_events(task.id) if e["kind"] == "tier_outcome"]
    assert len(outcomes) == 1
    assert json.loads(outcomes[0]["payload_json"])["escalated"] is True


def test_diff_threshold_S_to_M_escalates_without_plan_review_and_switches_audit_full(tmp_path: Path):
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        plan_review=False,
        escalation=EscalationConfig(max_files_S=2, max_lines_S=50, max_files_M=10, max_lines_M=600),
        notify_mode="verbose",
    )
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev("changed 4 files"),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-sm"
    wt.mkdir()
    mid_stats = DiffStats(files=("a.go", "b.go", "c.go", "d.go"), file_count=4, lines_added=40, lines_deleted=10)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/sm", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-sm", "diff --git a/a.go b/a.go\n+x\n", "hash-sm")),
        patch("devflow.pipeline.get_diff_numstat", return_value=mid_stats),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(14, "https://github.com/x/y/pull/14")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-sm"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-sm", "rayctl tweak helper"))
        orch.handle_incoming(_msg("m-sm-go", "go", root_id="m-sm", mentioned=False))

    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "dev-r1", "audit-r1", "release"]
    assert "diff_only" not in runner.calls[3]["prompt"]
    task = store.find_by_thread_or_root(thread_id=None, root_id="m-sm", parent_id=None)
    assert task is not None and task.tier == "M"
    assert any("升档至 `M`" in p["text"] for p in notifier.posts)


def test_sensitive_paths_hit_escalates_to_L_with_real_git_numstat(tmp_path: Path):
    # Create a real git repo to exercise git diff --numstat end-to-end
    wt = tmp_path / "real-wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=wt, check=True, capture_output=True)
    (wt / "auth").mkdir()
    (wt / "auth" / "guard.py").write_text("ALLOW = False\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=wt, check=True, capture_output=True)
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True).stdout.strip()

    (wt / "auth" / "guard.py").write_text("ALLOW = True\n# updated\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "touch auth"], cwd=wt, check=True, capture_output=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True).stdout.strip()

    cfg = _cfg_with_tiering(tmp_path, triage=True, sensitive_paths=("auth/*",))
    stats = get_diff_numstat(cfg, wt, base_sha, head_sha)
    assert stats.files == ("auth/guard.py",)
    assert stats.file_count == 1
    assert stats.total_lines == 3  # 2 added + 1 deleted

    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev("edited auth/guard.py"),
        {"status": "approve", "summary": "ok", "issues": []},
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/sens", base_sha)),
        patch("devflow.pipeline.commit_worktree_changes", return_value=(head_sha, "diff --git a/auth/guard.py b/auth/guard.py\n+ALLOW = True\n", "hash-sens")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(12, "https://github.com/x/y/pull/12")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, head_sha, base_sha)),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-sens"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-sens", "rayctl adjust flag"))
        orch.handle_incoming(_msg("m-sens-go", "go", root_id="m-sens", mentioned=False))

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-sens", parent_id=None)
    assert task is not None
    assert task.status == "DONE"
    assert task.tier == "L"
    assert "auth/guard.py" in (task.tier_reason or "")
    assert [c["stage"] for c in runner.calls] == ["triage", "plan", "dev-r1", "plan-review", "audit-r1", "release"]


def test_escalation_is_strictly_monotonic_never_downgrades(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True)
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "L", "reason": "高风险", "risk_flags": ["risk"]},
        _ok_plan(),
        {"status": "approve", "summary": "ok", "issues": []},
        _ok_dev("tiny 1-line fix"),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-mono"
    wt.mkdir()
    tiny_stats = DiffStats(files=("a.go",), file_count=1, lines_added=1, lines_deleted=0)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/mono", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff --git a/a.go b/a.go\n+x\n", "hash-mono")),
        patch("devflow.pipeline.get_diff_numstat", return_value=tiny_stats),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(13, "https://github.com/x/y/pull/13")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-mono"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-mono", "rayctl update handler"))
        orch.handle_incoming(_msg("m-mono-go", "go", root_id="m-mono", mentioned=False))

    task = store.find_by_thread_or_root(thread_id=None, root_id="m-mono", parent_id=None)
    assert task is not None
    assert task.tier == "L"
    assert not any(e["kind"] == "tier_escalated" for e in store.list_events(task.id))


def test_user_manual_upgrade_and_downgrade_rules_in_thread(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "小改", "risk_flags": []},
        _ok_plan(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m-up", "rayctl tweak text"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m-up", parent_id=None)
        assert task is not None and task.tier == "S" and task.status == "AWAITING_GO"

        # User replies "升级 L" in AWAITING_GO -> upgrades to L and records tier_history
        orch.handle_incoming(_msg("m-up-2", "升级 L", root_id="m-up", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None and task.tier == "L" and task.status == "AWAITING_GO"
        assert task.tier_history_list[-1]["from"] == "S"
        assert task.tier_history_list[-1]["to"] == "L"

        # Manual downgrade allowed in plan stage (AWAITING_GO)
        orch.handle_incoming(_msg("m-up-3", "tier M", root_id="m-up", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None and task.tier == "M"
        assert task.tier_history_list[-1]["from"] == "L"
        assert task.tier_history_list[-1]["to"] == "M"

        # Once paused in DEVELOPING (post-plan NEEDS_USER), upgrade works but downgrade is rejected!
        store.update_task(task.id, status="NEEDS_USER", paused_stage="DEVELOPING", last_question="check")
        orch.handle_incoming(_msg("m-up-4", "tier S", root_id="m-up", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None and task.tier == "M"  # downgrade refused!
        assert any("不允许手动降档" in p["text"] for p in notifier.posts)

        orch.handle_incoming(_msg("m-up-5", "升级 L", root_id="m-up", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None and task.tier == "L"  # upgrade accepted!


def test_store_migration_is_idempotent_on_legacy_db(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            chat_id TEXT NOT NULL,
            root_message_id TEXT NOT NULL UNIQUE,
            thread_id TEXT,
            project_id TEXT,
            request_text TEXT NOT NULL,
            preset TEXT,
            status TEXT NOT NULL,
            paused_stage TEXT,
            branch_name TEXT,
            worktree_path TEXT,
            base_sha TEXT,
            head_sha TEXT,
            pr_number INTEGER,
            pr_url TEXT,
            rework_count INTEGER NOT NULL DEFAULT 0,
            last_diff_hash TEXT,
            plan_json TEXT,
            last_review_json TEXT,
            last_question TEXT,
            user_notes_json TEXT NOT NULL DEFAULT '[]',
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO tasks (
            id, chat_id, root_message_id, request_text, status, created_at, updated_at
        ) VALUES ('DF-0101-001', 'c', 'm', 'legacy req', 'DONE', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store1 = TaskStore(db_path)
    store2 = TaskStore(db_path)  # idempotent second init
    task = store2.get_task("DF-0101-001")
    assert task is not None
    assert task.tier is None
    assert task.effective_tier == "M"
    assert task.tier_reason is None
    assert task.tier_history is None
    assert task.tier_history_list == []
    assert store1.get_task("DF-0101-001") is not None


def test_default_config_unchanged_runner_calls_and_params(tmp_path: Path):
    """With default config (triage=False, no tiers), runner call count and params match legacy behavior."""
    cfg = _make_cfg(tmp_path)
    assert cfg.pipeline.triage is False
    assert cfg.pipeline.tiers == {}
    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        _ok_plan(),
        _ok_dev(),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-def"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/def", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff --git a/a.go b/a.go\n+1\n", "hash-def")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(20, "https://github.com/x/y/pull/20")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-def"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        # Even with a high-risk keyword in request, default triage=False & no tiers keeps exact legacy flow!
        orch.handle_incoming(_msg("m-def", "rayctl update token parser"))
        orch.handle_incoming(_msg("m-def-go", "go", root_id="m-def", mentioned=False))

    assert [c["stage"] for c in runner.calls] == ["plan", "dev-r1", "audit-r1", "release"]
    assert runner.calls[0]["model"] == cfg.roles["supervisor"].model
    assert runner.calls[0]["effort"] == cfg.roles["supervisor"].effort
    assert runner.calls[1]["effort"] == cfg.roles["dev"].effort
    assert runner.calls[2]["effort"] == cfg.roles["audit"].effort
    assert "diff_only" not in runner.calls[2]["prompt"]
    assert "升档补审" not in runner.calls[2]["prompt"]


def test_tier_metrics_api_and_sensitive_paths_project_persistence(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)

    t1 = store.create_task(chat_id="c", root_message_id="m1", thread_id=None, project_id="rayctl", request_text="a", preset=None)
    t2 = store.create_task(chat_id="c", root_message_id="m2", thread_id=None, project_id="rayctl", request_text="b", preset=None)
    store.log_event(
        t1.id,
        "DONE",
        "tier_outcome",
        "tier=S",
        {"tier": "S", "escalated": False, "rework_count": 0, "total_duration_sec": 10.0, "stage_durations": {"PLANNING": 4.0, "DEVELOPING": 6.0}, "models": ["m1"]},
    )
    store.log_event(
        t2.id,
        "DONE",
        "tier_outcome",
        "tier=L",
        {"tier": "L", "escalated": True, "rework_count": 2, "total_duration_sec": 40.0, "stage_durations": {"PLANNING": 10.0, "DEVELOPING": 30.0}, "models": ["m1", "m2"]},
    )

    # Save sensitive_paths via project_admin and verify round-trip
    saved = save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "aliases": ["rayctl"],
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "stack": "Go",
            "description": "CLI tool",
            "test_commands": [["go", "test", "./..."]],
            "sensitive_paths": ["auth/*", "**/migrations/*.sql"],
            "deploy": {"type": "none"},
        },
    )
    assert saved["sensitive_paths"] == ["auth/*", "**/migrations/*.sql"]
    reloaded = load_config(cfg_path)
    assert reloaded.projects["rayctl"].sensitive_paths == ("auth/*", "**/migrations/*.sql")

    orch = Orchestrator(reloaded, store, FakeNotifier(reloaded.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    metrics = _tier_metrics(orch)
    assert metrics["S"]["tasks"] == 1 and metrics["S"]["avg_duration_sec"] == 10.0 and metrics["S"]["escalation_rate"] == 0.0
    assert metrics["L"]["tasks"] == 1 and metrics["L"]["avg_rework"] == 2.0 and metrics["L"]["escalation_rate"] == 1.0
    assert metrics["M"]["tasks"] == 0

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        code, body, _ = _http_json(handle.url + "/api/metrics/tiers")
        assert code == 200
        assert body["S"]["tasks"] == 1
        assert body["L"]["escalation_rate"] == 1.0

        code_p, projects, _ = _http_json(handle.url + "/api/projects")
        assert code_p == 200
        assert projects[0]["sensitive_paths"] == ["auth/*", "**/migrations/*.sql"]
    finally:
        handle.stop()


def test_export_includes_tier_and_config_example_loads_triage(tmp_path: Path):
    example = Path(__file__).parents[1] / "config.example.yaml"
    example_cfg = load_config(example)
    assert example_cfg.pipeline.triage is True
    assert "triage" in example_cfg.roles
    assert example_cfg.roles["triage"].cli == "agy"
    assert example_cfg.roles["triage"].model == "gemini-4-hydrogen-low"
    assert example_cfg.roles["triage"].effort == "low"
    assert example_cfg.roles["triage"].timeout_sec == 120
    assert "triage" not in example_cfg.feishu.bots
    assert example_cfg.pipeline.tiers["S"].supervisor_model == "gemini-4-neon-medium"
    assert example_cfg.pipeline.tiers["S"].audit_mode == "diff_only"
    assert example_cfg.pipeline.tiers["L"].plan_review is True
    assert example_cfg.pipeline.escalation.max_files_S == 3
    assert example_cfg.pipeline.escalation.max_lines_M == 600

    # Verify export_static includes tier & tier_reason
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    t = store.create_task(chat_id="c", root_message_id="m-exp", thread_id=None, project_id="rayctl", request_text="fix", preset=None)
    store.update_task(t.id, tier="S", tier_reason="手动指定 #S")
    out_dir = tmp_path / "dist"
    export_static_snapshot(cfg=cfg, out_dir=out_dir)
    snap = parse_snapshot_js((out_dir / "data.js").read_text(encoding="utf-8"))
    assert snap is not None
    assert snap["tasks"][0]["tier"] == "S"
    assert snap["tasks"][0]["tier_reason"] == "手动指定 #S"

    # Verify audit prompt diff_only vs full
    proj = cfg.projects["rayctl"]
    full_prompt = build_audit_prompt(proj, _ok_plan(), _ok_dev(), "diff --git a/x b/x\n+1", "ok", 1)
    diff_only_prompt = build_audit_prompt(proj, _ok_plan(), _ok_dev(), "diff --git a/x b/x\n+1", "ok", 1, audit_mode="diff_only")
    assert "diff_only" not in full_prompt
    assert "diff_only" in diff_only_prompt


def test_triage_schema_naming_and_three_layer_title_fallback(tmp_path: Path):
    assert "title" in TRIAGE_SCHEMA["properties"]
    assert "title" in TRIAGE_SCHEMA["required"]
    assert TRIAGE_SCHEMA["properties"]["title"] == {"type": "string"}

    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    prompt = build_triage_prompt(cfg, "rayctl: 优化节点列表筛选", cfg.projects["rayctl"])
    assert "title" in prompt and "中文" in prompt

    store = TaskStore(cfg.db_path)

    # 1. Triage returns `title` -> persisted immediately and included in triaged event
    runner1 = _RecordingRunner([
        {"tier": "S", "title": "优化节点列表筛选逻辑", "reason": "局部交互优化", "risk_flags": []},
        {**_ok_plan(), "title": "Plan Detailed Title"},
    ])
    orch1 = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner1, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch1.handle_incoming(_msg("m-name-1", "rayctl: 优化节点列表筛选"))
    t1 = store.find_by_thread_or_root(thread_id=None, root_id="m-name-1", parent_id=None)
    assert t1 is not None
    assert t1.title == "优化节点列表筛选逻辑"
    assert t1.display_title == "优化节点列表筛选逻辑"
    triaged_ev = next(e for e in store.list_events(t1.id) if e["kind"] == "triaged")
    assert json.loads(triaged_ev["payload_json"])["title"] == "优化节点列表筛选逻辑"

    # 2. Triage skipped (#fast) -> plan.title fills tasks.title
    runner2 = _RecordingRunner([
        {**_ok_plan(), "title": "修复配置文件解析异常"},
    ])
    orch2 = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner2, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch2.handle_incoming(_msg("m-name-2", "#fast rayctl: 修复配置文件解析异常"))
    t2 = store.find_by_thread_or_root(thread_id=None, root_id="m-name-2", parent_id=None)
    assert t2 is not None
    assert t2.title == "修复配置文件解析异常"
    assert t2.display_title == "修复配置文件解析异常"

    # 3. Before plan exists and without triage title -> display_title cleans tags/images/project prefix
    t3 = store.create_task(
        chat_id="c",
        root_message_id="m-name-3",
        thread_id=None,
        project_id="rayctl",
        request_text="#fast rayctl: [图片: /tmp/a.png] 清理超时重连日志。补充细节说明",
        preset="fast",
    )
    assert t3.title is None
    assert t3.display_title == "清理超时重连日志"


def test_legacy_db_idempotent_migration_backfills_title_and_finished_at(tmp_path: Path):
    db_path = tmp_path / "legacy_naming.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            chat_id TEXT NOT NULL,
            root_message_id TEXT NOT NULL UNIQUE,
            thread_id TEXT,
            project_id TEXT,
            request_text TEXT NOT NULL,
            preset TEXT,
            status TEXT NOT NULL,
            paused_stage TEXT,
            branch_name TEXT,
            worktree_path TEXT,
            base_sha TEXT,
            head_sha TEXT,
            pr_number INTEGER,
            pr_url TEXT,
            rework_count INTEGER NOT NULL DEFAULT 0,
            last_diff_hash TEXT,
            plan_json TEXT,
            last_review_json TEXT,
            last_question TEXT,
            user_notes_json TEXT NOT NULL DEFAULT '[]',
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO tasks (
            id, chat_id, root_message_id, project_id, request_text, status, plan_json, created_at, updated_at
        ) VALUES (
            'DF-0102-001', 'c', 'm-done', 'rayctl', 'raw req', 'DONE',
            '{"title": "旧库方案标题"}',
            '2026-01-02T01:00:00Z', '2026-01-02T02:30:00Z'
        );
        INSERT INTO tasks (
            id, chat_id, root_message_id, project_id, request_text, status, plan_json, created_at, updated_at
        ) VALUES (
            'DF-0102-002', 'c', 'm-active', 'rayctl', 'active req', 'DEVELOPING',
            NULL,
            '2026-01-02T03:00:00Z', '2026-01-02T03:10:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    store = TaskStore(db_path)
    store_again = TaskStore(db_path)  # idempotent second migration

    t_done = store_again.get_task("DF-0102-001")
    t_active = store_again.get_task("DF-0102-002")
    assert t_done is not None and t_active is not None
    assert t_done.title == "旧库方案标题"
    assert t_done.display_title == "旧库方案标题"
    assert t_done.finished_at == "2026-01-02T02:30:00Z"
    assert t_active.title is None
    assert t_active.finished_at is None

    # Updating non-status field with touch_updated_at=False preserves finished_at & updated_at
    store_again.update_task("DF-0102-001", worktree_path=None, touch_updated_at=False)
    t_after_clean = store_again.get_task("DF-0102-001")
    assert t_after_clean is not None
    assert t_after_clean.finished_at == "2026-01-02T02:30:00Z"
    assert t_after_clean.updated_at == "2026-01-02T02:30:00Z"

    # Reopening terminal task clears finished_at
    reopened = store_again.update_task("DF-0102-001", status="PLANNING")
    assert reopened.finished_at is None
    assert store.get_task("DF-0102-001").status == "PLANNING"


def test_tier_audit_override_and_fallback_preserved(tmp_path: Path):
    audit_fb = (
        RoleConfig("audit", "codex", "gpt-6.1-sol", "high", 60),
        RoleConfig("audit", "codex", "gpt-6-sol", "high", 60),
    )
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        tiers={
            "S": TierOverrideConfig(
                audit_model="gpt-6.1-sol",
                audit_effort="low",
            ),
            "M": TierOverrideConfig(
                audit_cli="agy",
                audit_model="gemini-4-neon-high",
            ),
            "L": TierOverrideConfig(),
        },
    )
    roles = dict(cfg.roles)
    roles["audit"] = replace(roles["audit"], fallback=audit_fb)
    cfg = replace(cfg, roles=roles)

    # resolve_tier_policy passes through audit_* in all three S/M/L branches
    p_s = resolve_tier_policy(cfg, "S")
    assert p_s.audit_cli is None
    assert p_s.audit_model == "gpt-6.1-sol"
    assert p_s.audit_effort == "low"

    p_m = resolve_tier_policy(cfg, "M")
    assert p_m.audit_cli == "agy"
    assert p_m.audit_model == "gemini-4-neon-high"
    assert p_m.audit_effort is None

    p_l = resolve_tier_policy(cfg, "L")
    assert p_l.audit_cli is None
    assert p_l.audit_model is None
    assert p_l.audit_effort is None

    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    proj = cfg.projects["rayctl"]

    # S tier: overrides audit model & effort, preserves cli and fallback tuple
    t_s = store.create_task(chat_id="c", root_message_id="m-aud-s", thread_id=None, project_id="rayctl", request_text="fix", preset=None)
    t_s = store.update_task(t_s.id, tier="S")
    role_s, _, active_s = orch._resolve_role_for_tier(t_s, "audit", proj)
    assert active_s is True
    assert role_s.cli == "codex"
    assert role_s.model == "gpt-6.1-sol"
    assert role_s.effort == "low"
    assert role_s.fallback == audit_fb

    # M tier: overrides audit cli & model, keeps base effort and fallback tuple
    t_m = store.create_task(chat_id="c", root_message_id="m-aud-m", thread_id=None, project_id="rayctl", request_text="feat", preset=None)
    t_m = store.update_task(t_m.id, tier="M")
    role_m, _, active_m = orch._resolve_role_for_tier(t_m, "audit", proj)
    assert active_m is True
    assert role_m.cli == "agy"
    assert role_m.model == "gemini-4-neon-high"
    assert role_m.effort == "high"
    assert role_m.fallback == audit_fb

    # Unconfigured tier overrides leave audit role untouched
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    cfg_plain = _cfg_with_tiering(plain_dir, triage=True, tiers={})
    roles_plain = dict(cfg_plain.roles)
    roles_plain["audit"] = replace(roles_plain["audit"], fallback=audit_fb)
    cfg_plain = replace(cfg_plain, roles=roles_plain)
    store_plain = TaskStore(cfg_plain.db_path)
    orch_plain = Orchestrator(cfg_plain, store_plain, FakeNotifier(cfg_plain.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    t_plain = store_plain.create_task(chat_id="c", root_message_id="m-aud-plain", thread_id=None, project_id="rayctl", request_text="fix", preset=None)
    t_plain = store_plain.update_task(t_plain.id, tier="S")
    role_plain, _, _ = orch_plain._resolve_role_for_tier(t_plain, "audit", cfg_plain.projects["rayctl"])
    assert role_plain.cli == "codex"
    assert role_plain.model == "gpt-6.2-sol"
    assert role_plain.effort == "high"
    assert role_plain.fallback == audit_fb


def test_auto_escalated_L_does_not_switch_to_heavy_while_triage_L_does(tmp_path: Path):
    base_cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        plan_review=False,
        escalation=EscalationConfig(
            max_files_S=2,
            max_lines_S=20,
            max_files_M=4,
            max_lines_M=50,
            escalated_effort_preset=None,
        ),
    )
    roles = dict(base_cfg.roles)
    roles["dev"] = replace(roles["dev"], effort="medium")
    roles["audit"] = replace(roles["audit"], effort="medium")
    presets = dict(base_cfg.effort_presets)
    presets["heavy"] = {
        "supervisor": "xhigh",
        "plan_reviewer": "xhigh",
        "dev": "xhigh",
        "audit": "xhigh",
        "release": "high",
    }
    presets["fast"] = {
        "supervisor": "low",
        "dev": "low",
        "audit": "low",
        "release": "low",
    }
    cfg = replace(base_cfg, roles=roles, effort_presets=presets)
    store = TaskStore(cfg.db_path)

    # 1. Auto-escalated S -> L: supplemental plan-review still runs, but audit & rework dev do NOT switch to heavy ("xhigh")
    runner_esc = _RecordingRunner([
        {"tier": "S", "reason": "看似小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev("changed 5 prod files"),
        {"status": "approve", "summary": "补充复核通过", "issues": []},
        {"status": "changes_requested", "summary": "需要补处理边界", "blocking_issues": ["handle nil"], "non_blocking_notes": [], "question": ""},
        _ok_dev("fixed nil case"),
        _ok_audit(),
        _ok_release(),
    ])
    orch_esc = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner_esc, registry=ProcessRegistry())
    wt_esc = tmp_path / "wt-auto-l"
    wt_esc.mkdir()
    big_stats = DiffStats(
        files=("a.go", "b.go", "c.go", "d.go", "e.go"),
        file_count=5,
        lines_added=60,
        lines_deleted=10,
        file_stats=(("a.go", 12, 2), ("b.go", 12, 2), ("c.go", 12, 2), ("d.go", 12, 2), ("e.go", 12, 2)),
    )
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt_esc, "devflow/autol", "base1")),
        patch(
            "devflow.pipeline.commit_worktree_changes",
            side_effect=[
                ("head-1", "diff --git a/a.go b/a.go\n+x\n", "hash-1"),
                ("head-2", "diff --git a/a.go b/a.go\n+y\n", "hash-2"),
            ],
        ),
        patch("devflow.pipeline.get_diff_numstat", return_value=big_stats),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(31, "https://github.com/x/y/pull/31")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-autol"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch_esc.handle_incoming(_msg("m-autol", "rayctl tweak helper"))
        orch_esc.handle_incoming(_msg("m-autol-go", "go", root_id="m-autol", mentioned=False))

    assert [c["stage"] for c in runner_esc.calls] == [
        "triage", "plan", "dev-r1", "plan-review", "audit-r1", "dev-r2", "audit-r2", "release",
    ]
    by_stage = {c["stage"]: c for c in runner_esc.calls}
    assert by_stage["audit-r1"]["effort"] == "medium"
    assert by_stage["dev-r2"]["effort"] == "medium"
    assert by_stage["audit-r2"]["effort"] == "medium"

    # Explicit escalated_effort_preset="fast" overrides preset for auto-escalated L
    t_autol = store.find_by_thread_or_root(thread_id=None, root_id="m-autol", parent_id=None)
    assert t_autol is not None and t_autol.tier == "L"
    cfg_fast_esc = replace(
        cfg,
        pipeline=replace(
            cfg.pipeline,
            escalation=replace(cfg.pipeline.escalation, escalated_effort_preset="fast"),
        ),
    )
    orch_fast_esc = Orchestrator(cfg_fast_esc, store, FakeNotifier(cfg.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    dev_fast_role, _, _ = orch_fast_esc._resolve_role_for_tier(t_autol, "dev", cfg.projects["rayctl"])
    audit_fast_role, _, _ = orch_fast_esc._resolve_role_for_tier(t_autol, "audit", cfg.projects["rayctl"])
    assert dev_fast_role.effort == "low"
    assert audit_fast_role.effort == "low"

    # 2. Triage directly判 L: dev & audit MUST still use heavy ("xhigh")
    runner_tri_l = _RecordingRunner([
        {"tier": "L", "reason": "核心架构改造", "risk_flags": ["architecture"]},
        _ok_plan(),
        {"status": "approve", "summary": "方案通过", "issues": []},
        _ok_dev("refactored"),
        _ok_audit(),
        _ok_release(),
    ])
    orch_tri_l = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner_tri_l, registry=ProcessRegistry())
    wt_tri = tmp_path / "wt-tri-l"
    wt_tri.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt_tri, "devflow/tril", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-t", "diff --git a/a.go b/a.go\n+x\n", "hash-t")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(32, "https://github.com/x/y/pull/32")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-tril"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch_tri_l.handle_incoming(_msg("m-tril", "rayctl redesign scheduler"))
        orch_tri_l.handle_incoming(_msg("m-tril-go", "go", root_id="m-tril", mentioned=False))

    by_stage_tri = {c["stage"]: c for c in runner_tri_l.calls}
    assert by_stage_tri["dev-r1"]["effort"] == "xhigh"
    assert by_stage_tri["audit-r1"]["effort"] == "xhigh"


def test_release_tier_override_model_and_effort(tmp_path: Path):
    rel_fb = (RoleConfig("release", "codex", "gpt-6.2-sol", "medium", 60),)
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        tiers={
            "S": TierOverrideConfig(release_model="gpt-6.1-mini", release_effort="low"),
            "M": TierOverrideConfig(release_effort="medium"),
            "L": TierOverrideConfig(release_model="gpt-6.2-sol", release_effort="high"),
        },
    )
    roles = dict(cfg.roles)
    roles["release"] = replace(roles["release"], fallback=rel_fb)
    cfg = replace(cfg, roles=roles)

    assert resolve_tier_policy(cfg, "S").release_model == "gpt-6.1-mini"
    assert resolve_tier_policy(cfg, "S").release_effort == "low"
    assert resolve_tier_policy(cfg, "M").release_model is None
    assert resolve_tier_policy(cfg, "M").release_effort == "medium"
    assert resolve_tier_policy(cfg, "L").release_model == "gpt-6.2-sol"
    assert resolve_tier_policy(cfg, "L").release_effort == "high"

    store = TaskStore(cfg.db_path)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev(),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-rel-tier"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/rel-s", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-r", "diff --git a/a.go b/a.go\n+1\n", "hash-r")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(33, "https://github.com/x/y/pull/33")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-r"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m-rel-s", "rayctl fix typo"))
        orch.handle_incoming(_msg("m-rel-s-go", "go", root_id="m-rel-s", mentioned=False))

    rel_call = next(c for c in runner.calls if c["stage"] == "release")
    assert rel_call["model"] == "gpt-6.1-mini"
    assert rel_call["effort"] == "low"

    # Direct check: fallback preserved and inactive tiering keeps legacy behavior
    task_s = store.find_by_thread_or_root(thread_id=None, root_id="m-rel-s", parent_id=None)
    assert task_s is not None
    resolved_rel, _, active = orch._resolve_role_for_tier(task_s, "release", cfg.projects["rayctl"])
    assert active is True
    assert resolved_rel.fallback == rel_fb

    off_dir = tmp_path / "off"
    off_dir.mkdir()
    cfg_off = _cfg_with_tiering(off_dir, triage=False, tiers={})
    store_off = TaskStore(cfg_off.db_path)
    orch_off = Orchestrator(cfg_off, store_off, FakeNotifier(cfg_off.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    t_off = store_off.create_task(chat_id="c", root_message_id="m-rel-off", thread_id=None, project_id="rayctl", request_text="fix", preset="fast")
    rel_off, pol_off, active_off = orch_off._resolve_role_for_tier(t_off, "release", cfg_off.projects["rayctl"])
    assert active_off is False and pol_off is None
    assert rel_off == cfg_off.role_with_preset("release", "fast")


def _make_unified_diff(file_line_counts: list[tuple[str, int]]) -> str:
    chunks: list[str] = []
    for path, count in file_line_counts:
        chunks.append(f"diff --git a/{path} b/{path}")
        chunks.append(f"--- a/{path}")
        chunks.append(f"+++ b/{path}")
        for idx in range(count):
            chunks.append(f"+line_{idx} = {idx}")
    return "\n".join(chunks) + "\n"


def test_escalation_excludes_test_files_but_keeps_sensitive_paths_in_tests(tmp_path: Path):
    # 1. Verify fallback unified diff text parser tracks per-file lines accurately
    diff_s_ok = _make_unified_diff([("devflow/app.py", 38), ("tests/test_app.py", 104)])
    parsed = parse_diff_text_stats(diff_s_ok)
    assert parsed.file_count == 2
    assert parsed.total_lines == 142
    assert parsed.file_stats == (("devflow/app.py", 38, 0), ("tests/test_app.py", 104, 0))

    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        escalation=EscalationConfig(max_files_S=3, max_lines_S=120, max_files_M=10, max_lines_M=600),
    )
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    proj = cfg.projects["rayctl"]
    non_git_wt = tmp_path / "wt-nogit"
    non_git_wt.mkdir()

    # 2. 1 prod file (38 lines) + tests/ (104 lines) -> total 142 > 120, but prod within S threshold -> stays S
    t1 = store.create_task(chat_id="c", root_message_id="m-excl-1", thread_id=None, project_id="rayctl", request_text="fix", preset=None)
    t1 = store.update_task(t1.id, tier="S")
    t1_after, _ = orch._maybe_escalate_after_dev(t1, proj, non_git_wt, "base", "head", diff_s_ok, 1)
    assert t1_after.tier == "S"
    assert not any(e["kind"] == "tier_escalated" for e in store.list_events(t1.id))

    # 3. 4 prod files (40 lines) + tests/ (80 lines) -> prod files > 3 -> escalates S -> M with prod/test breakdown in reason
    diff_s_to_m = _make_unified_diff([
        ("devflow/a.py", 10),
        ("devflow/b.py", 10),
        ("devflow/c.py", 10),
        ("devflow/d.py", 10),
        ("tests/test_abcd.py", 80),
    ])
    t2 = store.create_task(chat_id="c", root_message_id="m-excl-2", thread_id=None, project_id="rayctl", request_text="feat", preset=None)
    t2 = store.update_task(t2.id, tier="S")
    t2_after, _ = orch._maybe_escalate_after_dev(t2, proj, non_git_wt, "base", "head", diff_s_to_m, 1)
    assert t2_after.tier == "M"
    assert "业务 4 文件 / 40 行（另有测试 80 行未计入）" in (t2_after.tier_reason or "")
    esc_ev = next(e for e in store.list_events(t2.id) if e["kind"] == "tier_escalated")
    assert "业务 4 文件 / 40 行（另有测试 80 行未计入）" in (esc_ev["summary"] + (esc_ev.get("payload_json") or ""))

    # 4. Sensitive path inside tests/ STILL escalates to L
    proj_sens = replace(proj, sensitive_paths=("tests/test_secret.py",))
    diff_sens_test = _make_unified_diff([("tests/test_secret.py", 10)])
    runner_sens = _RecordingRunner([{"status": "approve", "summary": "ok", "issues": []}])
    orch_sens = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner_sens, registry=ProcessRegistry())
    t3 = store.create_task(chat_id="c", root_message_id="m-excl-3", thread_id=None, project_id="rayctl", request_text="test", preset=None)
    t3 = store.update_task(t3.id, tier="S")
    t3_after, _ = orch_sens._maybe_escalate_after_dev(t3, proj_sens, non_git_wt, "base", "head", diff_sens_test, 1)
    assert t3_after.tier == "L"
    assert "tests/test_secret.py" in (t3_after.tier_reason or "")

    # 5. Real git repo `get_diff_numstat` populates per-file `file_stats`
    wt_git = tmp_path / "wt-git-numstat"
    wt_git.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=wt_git, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=wt_git, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=wt_git, check=True, capture_output=True)
    (wt_git / "src").mkdir()
    (wt_git / "tests").mkdir()
    (wt_git / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (wt_git / "tests" / "test_main.py").write_text("def test_x(): pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt_git, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=wt_git, check=True, capture_output=True)
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt_git, check=True, capture_output=True, text=True).stdout.strip()

    (wt_git / "src" / "main.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
    (wt_git / "tests" / "test_main.py").write_text("def test_x():\n    assert 1 == 1\n    assert 2 == 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt_git, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=wt_git, check=True, capture_output=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt_git, check=True, capture_output=True, text=True).stdout.strip()

    git_stats = get_diff_numstat(cfg, wt_git, base_sha, head_sha)
    assert dict((p, (a, d)) for p, a, d in git_stats.file_stats) == {
        "src/main.py": (2, 1),
        "tests/test_main.py": (3, 1),
    }

    # 6. config.example.yaml loads new tier/escalation/fallback fields & legacy config loads with defaults
    example_cfg = load_config(Path(__file__).parents[1] / "config.example.yaml")
    assert example_cfg.pipeline.tiers["S"].audit_model == "gpt-6.1-sol"
    assert example_cfg.pipeline.tiers["S"].release_effort == "low"
    assert example_cfg.pipeline.tiers["M"].audit_model == "gpt-6.2-sol"
    assert example_cfg.pipeline.tiers["M"].release_effort == "medium"
    assert example_cfg.pipeline.escalation.escalated_effort_preset is None
    assert example_cfg.pipeline.escalation.test_path_globs == DEFAULT_ESCALATION_TEST_PATH_GLOBS
    assert [(fb.cli, fb.model, fb.effort) for fb in example_cfg.roles["supervisor"].fallback] == [
        ("agy", "gemini-4-neon-high", "high"),
        ("agy", "claude-opus-5-5-high", "high"),
        ("codex", "gpt-6.3-astra", "high"),
    ]

    legacy_path, _ = _write_temp_config(tmp_path / "legacy_cfg")
    legacy_cfg = load_config(legacy_path)
    assert legacy_cfg.pipeline.escalation.escalated_effort_preset is None
    assert legacy_cfg.pipeline.escalation.test_path_globs == DEFAULT_ESCALATION_TEST_PATH_GLOBS


def test_three_dot_net_diff_after_merging_large_main_commit_prevents_false_escalation(tmp_path: Path):
    """AC3: Merging a 700-line commit from origin/main into a small task branch must NOT trigger M -> L escalation;
    commit_worktree_changes, get_diff_numstat, and pipeline base_sha all advance to merge-base(origin/main, HEAD)."""
    from devflow.git_ops import commit_worktree_changes, resolve_merge_base

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    mirror = tmp_path / "repos" / "rayctl"
    subprocess.run(["git", "clone", "-q", str(bare), str(mirror)], check=True)

    def _git_run(cwd: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            text=True,
        ).strip()

    (mirror / "small.py").write_text("x = 1\n", encoding="utf-8")
    _git_run(mirror, "add", ".")
    _git_run(mirror, "commit", "-qm", "init")
    _git_run(mirror, "branch", "-M", "main")
    _git_run(mirror, "push", "-qu", "origin", "main")
    base_sha_1 = _git_run(mirror, "rev-parse", "origin/main")

    # Task branch forks from base_sha_1 and makes a tiny 3-line change
    wt = tmp_path / "wt-small"
    _git_run(mirror, "worktree", "add", "-q", "-b", "feat/small", str(wt), "origin/main")
    (wt / "small.py").write_text("x = 2\ny = 3\nz = 4\n", encoding="utf-8")
    _git_run(wt, "add", "small.py")
    _git_run(wt, "commit", "-qm", "small feature")

    # Another PR merges a 700-line business file (> max_lines_M = 600) onto origin/main
    big_content = "".join(f"LINE_{i} = {i}\n" for i in range(700))
    (mirror / "big_main_feature.py").write_text(big_content, encoding="utf-8")
    _git_run(mirror, "add", "big_main_feature.py")
    _git_run(mirror, "commit", "-qm", "big main feature 700 lines")
    _git_run(mirror, "push", "-qu", "origin", "main")
    _git_run(mirror, "fetch", "origin", "main")
    new_main_sha = _git_run(mirror, "rev-parse", "origin/main")

    # Task branch merges origin/main
    _git_run(wt, "merge", "--no-edit", "origin/main")
    # Make one tiny uncommitted tweak so commit_worktree_changes commits and computes 3-dot diff
    (wt / "small.py").write_text("x = 2\ny = 3\nz = 5\n", encoding="utf-8")

    cfg = _cfg_with_tiering(tmp_path / "cfg_3dot", triage=True)
    proj = cfg.projects["rayctl"]

    # 1. commit_worktree_changes returns net diff ONLY for small.py (not big_main_feature.py)
    head_sha, diff_text, diff_hash = commit_worktree_changes(
        cfg, wt, base_sha_1, "small tweak", default_branch="main"
    )
    assert diff_hash
    assert "small.py" in diff_text
    assert "big_main_feature.py" not in diff_text

    # 2. resolve_merge_base & get_diff_numstat (both explicit default_branch and auto-probe) return only small.py
    mb = resolve_merge_base(cfg, wt, base_sha_1, head_sha, default_branch="main")
    assert mb == new_main_sha
    stats_explicit = get_diff_numstat(cfg, wt, base_sha_1, head_sha, default_branch="main")
    stats_auto = get_diff_numstat(cfg, wt, base_sha_1, head_sha)
    assert stats_explicit.files == ("small.py",)
    assert stats_auto.files == ("small.py",)
    assert stats_explicit.total_lines < 20
    assert stats_auto.total_lines < 20

    # 3. _maybe_escalate_after_dev does NOT falsely escalate M -> L
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    t = store.create_task(chat_id="c", root_message_id="m-3dot", thread_id=None, project_id="rayctl", request_text="small", preset=None)
    t = store.update_task(t.id, tier="M", base_sha=base_sha_1, head_sha=head_sha, worktree_path=str(wt), branch_name="feat/small")
    t_after, _ = orch._maybe_escalate_after_dev(t, proj, wt, base_sha_1, head_sha, diff_text, 1)
    assert t_after.tier == "M"

    # 4. Pipeline DEVELOPING step updates tasks.base_sha to the advanced merge-base
    t2 = store.create_task(chat_id="c", root_message_id="m-3dot-pipe", thread_id=None, project_id="rayctl", request_text="small", preset=None)
    store.update_task(
        t2.id,
        status="DEVELOPING",
        tier="M",
        worktree_path=str(wt),
        branch_name="feat/small",
        base_sha=base_sha_1,
        plan_json=json.dumps({"title": "small", "summary": "s", "files_to_change": ["small.py"]}),
    )

    class _DoneRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage.startswith("dev-"):
                return RunResult({"status": "ok", "summary": "ok", "changed_files": ["small.py"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""}, "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("audit-"):
                return RunResult({"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""}, "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            return RunResult({"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""}, "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)

    orch2 = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_DoneRunner(), registry=ProcessRegistry())
    with (
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(5, "https://example/5")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, head_sha, new_main_sha)),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-3dot"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        final_t2 = orch2.run_delivery_stages(t2.id)
    assert final_t2.status == "DONE"
    assert final_t2.tier == "M"
    assert final_t2.base_sha == new_main_sha
