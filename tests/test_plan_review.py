"""Unit tests for plan stage cross-review (supervisor -> plan_reviewer -> bounded 1-round revision)."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

from devflow.config import AppConfig, PipelineConfig, RoleConfig, load_config
from devflow.pipeline import Orchestrator
from devflow.prompts import PLAN_REVIEW_SCHEMA, PLAN_SCHEMA
from devflow.runners import CancelledError, ModelCapacityError, ProcessRegistry, RunResult
from devflow.store import TaskStore
from devflow.web import _model_metrics
from tests.test_pipeline import FakeNotifier, _make_cfg, _msg, _ok_plan


class _PlanReviewRunner:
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
        self.calls.append({
            "task_id": task_id,
            "stage": stage,
            "role": role_cfg.role,
            "cli": role_cfg.cli,
            "model": role_cfg.model,
            "effort": role_cfg.effort,
            "prompt": prompt,
            "schema": schema,
            "cwd": cwd,
            "add_dirs": list(add_dirs or []),
            "read_only": read_only,
            "resume_session_id": resume_session_id,
            "has_failover": on_failover is not None,
            "has_heartbeat": on_heartbeat is not None,
        })
        if on_session_id and not resume_session_id:
            on_session_id("sess-plan-1")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return RunResult(
            data=outcome,
            raw_output="{}",
            duration_sec=0.2,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=resume_session_id or "sess-plan-1",
        )


def _cfg_with_plan_review(
    tmp_path: Path,
    *,
    plan_review: bool = True,
    include_reviewer: bool = True,
    supervisor_cli: str = "agy",
) -> AppConfig:
    base = _make_cfg(tmp_path)
    roles = dict(base.roles)
    roles["supervisor"] = RoleConfig("supervisor", supervisor_cli, "gemini-4-carbon-high", "high", 60)
    if include_reviewer:
        roles["plan_reviewer"] = RoleConfig("plan_reviewer", "agy", "claude-opus-5-5-high", "high", 60)
    presets = dict(base.effort_presets)
    presets["heavy"] = {"supervisor": "xhigh", "plan_reviewer": "xhigh", "dev": "high"}
    presets["fast"] = {"supervisor": "medium", "dev": "low"}
    return replace(
        base,
        roles=roles,
        effort_presets=presets,
        pipeline=PipelineConfig(require_plan_approval=True, max_rework=2, merge_method="squash", plan_review=plan_review),
    )


def test_plan_review_approve_goes_straight_to_awaiting_go_and_records_metrics(tmp_path: Path):
    cfg = _cfg_with_plan_review(tmp_path, plan_review=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _PlanReviewRunner([
        _ok_plan(),
        {
            "status": "approve",
            "summary": "方案准确覆盖需求，改动文件与测试合理",
            "issues": [
                {
                    "severity": "minor",
                    "point": "可补充边界参数用例",
                    "evidence": "cmd/node.go",
                    "suggestion": "增加空值测试",
                }
            ],
        },
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    orch.memory.write("role", "plan_reviewer", "重点核实接口兼容性")

    mirror = tmp_path / "repos/rayctl"
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=mirror):
        orch.handle_incoming(_msg("pr-ok", "#heavy rayctl add health flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="pr-ok", parent_id=None)
    assert task is not None
    assert task.status == "AWAITING_GO"
    assert len(runner.calls) == 2

    plan_call, review_call = runner.calls
    assert plan_call["stage"] == "plan"
    assert review_call["stage"] == "plan-review"
    assert review_call["role"] == "plan_reviewer"
    assert review_call["effort"] == "xhigh"
    assert review_call["read_only"] is True
    assert review_call["schema"] is PLAN_REVIEW_SCHEMA
    assert review_call["cwd"] == plan_call["cwd"]
    assert review_call["add_dirs"] == plan_call["add_dirs"]
    assert review_call["has_failover"] is True
    assert review_call["has_heartbeat"] is True
    assert "重点核实接口兼容性" in review_call["prompt"]

    assert task.plan is not None
    assert task.plan["_review"]["status"] == "approve"
    assert task.plan["_review"]["model"] == "claude-opus-5-5-high"
    assert task.plan["_review"]["revised"] is False

    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert "交叉复核" in plan_md
    assert "claude-opus-5-5-high" in plan_md
    assert "可补充边界参数用例" in plan_md
    assert any("交叉复核" in post["text"] for post in notifier.posts)

    events = store.list_events(task.id)
    review_events = [e for e in events if e["kind"] == "plan_review"]
    assert len(review_events) == 1
    payload = json.loads(review_events[0]["payload_json"])
    assert payload["_meta"]["model"] == "claude-opus-5-5-high"

    metrics = _model_metrics(orch, cfg)
    assert metrics["claude-opus-5-5-high"]["completions"] >= 1


def test_plan_review_revise_runs_supervisor_once_and_stores_revised_plan(tmp_path: Path):
    cfg = _cfg_with_plan_review(tmp_path, plan_review=True, supervisor_cli="agy")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    revised_plan = {
        **_ok_plan(),
        "title": "Add health flag (revised)",
        "files_to_change": ["cmd/node.go", "cmd/node_test.go"],
        "review_responses": ["[采纳] #1 已补充 cmd/node_test.go 单测步骤"],
    }
    runner = _PlanReviewRunner([
        _ok_plan(),
        {
            "status": "revise",
            "summary": "缺少单元测试文件与错误路径覆盖",
            "issues": [
                {
                    "severity": "major",
                    "point": "未列出对应单测文件",
                    "evidence": "files_to_change 仅包含 cmd/node.go",
                    "suggestion": "补充 cmd/node_test.go",
                }
            ],
        },
        revised_plan,
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("pr-rev", "rayctl add health flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="pr-rev", parent_id=None)
    assert task is not None
    assert task.status == "AWAITING_GO"
    assert [c["stage"] for c in runner.calls] == ["plan", "plan-review", "plan-revise"]

    revise_call = runner.calls[2]
    assert revise_call["role"] == "supervisor"
    assert revise_call["read_only"] is True
    assert revise_call["schema"] is PLAN_SCHEMA
    assert revise_call["resume_session_id"] == "sess-plan-1"
    assert "未列出对应单测文件" in revise_call["prompt"]

    assert task.plan is not None
    assert task.plan["title"] == "Add health flag (revised)"
    assert task.plan["files_to_change"] == ["cmd/node.go", "cmd/node_test.go"]
    assert task.plan["_review"]["status"] == "revise"
    assert task.plan["_review"]["revised"] is True
    assert task.plan["_review"]["responses"] == ["[采纳] #1 已补充 cmd/node_test.go 单测步骤"]

    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert "交叉复核" in plan_md
    assert "未列出对应单测文件" in plan_md
    assert "[采纳] #1 已补充 cmd/node_test.go 单测步骤" in plan_md
    assert any("已按独立复核意见完成修订（采纳 1 条 / 未采纳 0 条）" in post["text"] for post in notifier.posts)
    assert not any("cmd/node_test.go" in post["text"] for post in notifier.posts)
    assert "user_brief" in revise_call["prompt"]


def test_plan_review_revise_non_agy_rebuilds_prompt_without_resume(tmp_path: Path):
    cfg = _cfg_with_plan_review(tmp_path, plan_review=True, supervisor_cli="codex")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _PlanReviewRunner([
        _ok_plan(),
        {
            "status": "revise",
            "summary": "缺少边界说明",
            "issues": [
                {
                    "severity": "blocker",
                    "point": "缺少错误处理",
                    "evidence": "cmd/node.go:10",
                    "suggestion": "补充非零退出码处理",
                }
            ],
        },
        {**_ok_plan(), "title": "Revised non-agy plan", "review_responses": ["[采纳] #1 已补充错误处理"]},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("pr-codex", "rayctl add health flag"))

    assert [c["stage"] for c in runner.calls] == ["plan", "plan-review", "plan-revise"]
    revise_call = runner.calls[2]
    assert revise_call["resume_session_id"] is None
    assert "rayctl add health flag" in revise_call["prompt"]
    assert "Add health flag" in revise_call["prompt"]
    assert "缺少错误处理" in revise_call["prompt"]


def test_plan_review_exception_does_not_block_and_marks_unreviewed(tmp_path: Path):
    cfg = _cfg_with_plan_review(tmp_path, plan_review=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _PlanReviewRunner([
        _ok_plan(),
        ModelCapacityError("claude-opus capacity exhausted"),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("pr-err", "rayctl add health flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="pr-err", parent_id=None)
    assert task is not None
    assert task.status == "AWAITING_GO"
    assert len(runner.calls) == 2
    assert task.plan is not None
    assert task.plan["_review"]["status"] == "skipped"

    events = store.list_events(task.id)
    assert any(e["kind"] == "plan_review_skipped" for e in events)

    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert "未复核" in plan_md
    assert "capacity exhausted" in plan_md
    assert any("未复核" in post["text"] for post in notifier.posts)


def test_plan_review_cancelled_returns_without_awaiting_go(tmp_path: Path):
    cfg = _cfg_with_plan_review(tmp_path, plan_review=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _PlanReviewRunner([
        _ok_plan(),
        CancelledError("cancelled during plan-review"),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("pr-cancel", "rayctl add health flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="pr-cancel", parent_id=None)
    assert task is not None
    assert task.status != "AWAITING_GO"
    assert len(runner.calls) == 2


def test_plan_review_disabled_or_fast_or_missing_role_skips_review(tmp_path: Path):
    # 1. plan_review=False -> runner called once
    cfg_off = _cfg_with_plan_review(tmp_path / "off", plan_review=False)
    store_off = TaskStore(cfg_off.db_path)
    runner_off = _PlanReviewRunner([_ok_plan()])
    orch_off = Orchestrator(cfg_off, store_off, FakeNotifier(cfg_off.feishu), runner=runner_off, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "off/repos/rayctl"):
        orch_off.handle_incoming(_msg("pr-off", "rayctl fix"))
    task_off = store_off.find_by_thread_or_root(thread_id=None, root_id="pr-off", parent_id=None)
    assert task_off is not None and task_off.status == "AWAITING_GO"
    assert len(runner_off.calls) == 1
    assert "_review" not in (task_off.plan or {})

    # 2. #fast preset -> skips review
    cfg_fast = _cfg_with_plan_review(tmp_path / "fast", plan_review=True)
    store_fast = TaskStore(cfg_fast.db_path)
    runner_fast = _PlanReviewRunner([_ok_plan()])
    orch_fast = Orchestrator(cfg_fast, store_fast, FakeNotifier(cfg_fast.feishu), runner=runner_fast, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "fast/repos/rayctl"):
        orch_fast.handle_incoming(_msg("pr-fast", "#fast rayctl quick fix"))
    task_fast = store_fast.find_by_thread_or_root(thread_id=None, root_id="pr-fast", parent_id=None)
    assert task_fast is not None and task_fast.status == "AWAITING_GO"
    assert len(runner_fast.calls) == 1
    assert any(e["kind"] == "plan_review_skipped" for e in store_fast.list_events(task_fast.id))

    # 3. plan_review=True but plan_reviewer role missing -> skips without error
    cfg_missing = _cfg_with_plan_review(tmp_path / "missing", plan_review=True, include_reviewer=False)
    store_missing = TaskStore(cfg_missing.db_path)
    runner_missing = _PlanReviewRunner([_ok_plan()])
    orch_missing = Orchestrator(cfg_missing, store_missing, FakeNotifier(cfg_missing.feishu), runner=runner_missing, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "missing/repos/rayctl"):
        orch_missing.handle_incoming(_msg("pr-miss", "rayctl fix"))
    task_missing = store_missing.find_by_thread_or_root(thread_id=None, root_id="pr-miss", parent_id=None)
    assert task_missing is not None and task_missing.status == "AWAITING_GO"
    assert len(runner_missing.calls) == 1
    assert any(e["kind"] == "plan_review_skipped" for e in store_missing.list_events(task_missing.id))


def test_config_example_loads_with_plan_reviewer():
    example = Path(__file__).parents[1] / "config.example.yaml"
    cfg = load_config(example)
    assert cfg.pipeline.plan_review is True
    assert cfg.roles["supervisor"].cli == "agy"
    assert cfg.roles["supervisor"].model == "gemini-4-carbon-high"
    assert "plan_reviewer" in cfg.roles
    pr = cfg.roles["plan_reviewer"]
    assert pr.cli == "agy"
    assert pr.model == "claude-opus-5-5-high"
    assert pr.effort == "high"
    assert any(fb.model == "gemini-4-neon-high" for fb in pr.fallback)
