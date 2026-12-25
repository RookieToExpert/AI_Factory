"""Offline tests for explicit project locking across DB migration, Web, Plan/Revision, Scheduler, and Reopen."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import time
from unittest.mock import patch
from urllib.request import Request, urlopen

from devflow.config import AppConfig, BotConfig, FeishuConfig, PipelineConfig, ProjectConfig, ProxyConfig, RoleConfig
from devflow.feishu import IncomingMessage
from devflow.pipeline import Orchestrator
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from devflow.web import start_web_server
from devflow.workflows import default_workflows
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _msg


def _two_project_cfg(tmp_path: Path, *, plan_review: bool = False) -> AppConfig:
    roles = {
        "supervisor": RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60),
        "dev": RoleConfig("dev", "codex", "gpt-6.2-astra", "medium", 60),
        "audit": RoleConfig("audit", "codex", "gpt-6.2-sol", "high", 60),
        "release": RoleConfig("release", "codex", "gpt-6.1-terra", "low", 60),
    }
    if plan_review:
        roles["plan_reviewer"] = RoleConfig("plan_reviewer", "agy", "claude-opus-5-5-high", "high", 60)
    return AppConfig(
        data_dir=tmp_path,
        env_path="/usr/bin:/bin",
        proxy=ProxyConfig(),
        feishu=FeishuConfig(
            chat_id="oc_test",
            owner_open_id="ou_owner",
            require_mention=True,
            bots={r: BotConfig(r, r, tmp_path / f"{r}.env") for r in ("supervisor", "dev", "audit", "release")},
        ),
        roles=roles,
        effort_presets={},
        pipeline=PipelineConfig(require_plan_approval=True, max_rework=2, plan_review=plan_review),
        projects={
            "proj_a": ProjectConfig(
                id="proj_a",
                label="Project Alpha",
                aliases=("proj_a", "alpha", "阿尔法"),
                repository="example/proj_a",
                default_branch="main",
                stack="Python",
                description="Alpha service",
                test_commands=(),
            ),
            "proj_b": ProjectConfig(
                id="proj_b",
                label="Project Beta",
                aliases=("proj_b", "beta", "贝塔"),
                repository="example/proj_b",
                default_branch="main",
                stack="Python",
                description="Beta service",
                test_commands=(),
            ),
        },
        workflows=default_workflows(),
    )


def _plan_for(pid: str, title: str = "Plan title") -> dict:
    return {
        "status": "ok",
        "project_id": pid,
        "title": title,
        "summary": "summary",
        "architecture_notes": "notes",
        "files_to_change": ["app.py"],
        "implementation_steps": ["step 1"],
        "acceptance_criteria": ["test passes"],
        "risks": [],
        "question": "",
    }


def test_legacy_state_db_migration_is_idempotent_and_backfills_issues(tmp_path: Path):
    db_path = tmp_path / "state.db"
    # Create legacy tasks table WITHOUT project_locked column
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
            updated_at TEXT NOT NULL,
            issue_number INTEGER
        );
        INSERT INTO tasks (id, chat_id, root_message_id, project_id, request_text, status, created_at, updated_at, issue_number)
        VALUES
            ('DF-0101-001', 'oc_test', 'r-plain', 'proj_a', 'plain task', 'DONE', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', NULL),
            ('DF-0101-002', 'oc_test', 'r-issue', 'proj_b', 'issue task', 'AWAITING_GO', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 12);
        """
    )
    conn.commit()
    conn.close()

    # Initialize twice to confirm idempotency
    store1 = TaskStore(db_path)
    store2 = TaskStore(db_path)

    plain = store2.get_task("DF-0101-001")
    issue = store2.get_task("DF-0101-002")
    assert plain is not None and plain.project_locked == 0
    assert issue is not None and issue.project_locked == 1
    assert store1.get_task("DF-0101-002").project_locked == 1


def test_web_selected_project_locks_against_alias_and_model_drift_including_revision_and_reopen(tmp_path: Path):
    cfg = _two_project_cfg(tmp_path, plan_review=True)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    # 1) Initial plan returns proj_a (wrong!)
    # 2) Plan reviewer requests revision
    # 3) Plan revision AGAIN returns proj_a (wrong!)
    # 4) Reopen plan returns proj_a (wrong!)
    runner = ScriptedRunner(
        [
            _plan_for("proj_a", "Initial plan"),
            {
                "status": "revise",
                "summary": "补齐边界条件",
                "issues": [
                    {
                        "severity": "major",
                        "point": "缺少异常处理",
                        "evidence": "app.py",
                        "suggestion": "增加校验",
                    }
                ],
            },
            {**_plan_for("proj_a", "Revised plan"), "review_responses": ["[采纳] #1 已补充"]},
            _plan_for("proj_a", "Reopened plan"),
            {"status": "approve", "summary": "通过", "issues": []},
        ]
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/proj_b"):
            req = Request(
                f"{handle.url}/api/tasks",
                data=json.dumps(
                    {
                        "project_id": "proj_b",
                        "request_text": "参考 alpha 模块的日志格式做对齐优化",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                assert resp.status == 202
                root_id = json.loads(resp.read().decode())["root_message_id"]

            deadline = time.time() + 5
            task = None
            while time.time() < deadline:
                task = store.find_by_thread_or_root(thread_id=root_id, root_id=root_id, parent_id=None)
                if task and task.status == "AWAITING_GO":
                    break
                time.sleep(0.05)

            assert task is not None
            assert task.status == "AWAITING_GO"
            assert task.project_id == "proj_b"
            assert task.project_locked == 1
            assert not task.request_text.startswith("proj_b:")
            assert task.plan is not None and task.plan["project_id"] == "proj_b"
            enforced_events = [ev for ev in store.list_events(task.id) if ev["kind"] == "project_lock_enforced"]
            assert len(enforced_events) == 2

            # Complete and reopen via ordinary text feedback -> stays locked to proj_b
            store.update_task(task.id, status="DONE")
            orch.handle_incoming(
                _msg("m-reopen-lock", "继续把 alpha 兼容逻辑也补上", root_id=task.root_message_id)
            )
            reopened = store.get_task(task.id)
            assert reopened is not None
            assert reopened.status == "AWAITING_GO"
            assert reopened.project_id == "proj_b"
            assert reopened.project_locked == 1
            assert reopened.plan is not None and reopened.plan["project_id"] == "proj_b"
    finally:
        handle.stop()


def test_web_auto_detect_without_project_id_remains_unlocked(tmp_path: Path):
    cfg = _two_project_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([_plan_for("proj_a", "Auto plan")])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/proj_a"):
            req = Request(
                f"{handle.url}/api/tasks",
                data=json.dumps({"project_id": "", "request_text": "修复 alpha 的报错"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                assert resp.status == 202
                root_id = json.loads(resp.read().decode())["root_message_id"]

            deadline = time.time() + 5
            task = None
            while time.time() < deadline:
                task = store.find_by_thread_or_root(thread_id=root_id, root_id=root_id, parent_id=None)
                if task and task.status == "AWAITING_GO":
                    break
                time.sleep(0.05)

            assert task is not None
            assert task.project_id == "proj_a"
            assert task.project_locked == 0
    finally:
        handle.stop()


def test_schedule_task_mode_locks_configured_project(tmp_path: Path):
    cfg = _two_project_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    # Even if supervisor tries to return proj_a, schedule locked proj_b
    runner = ScriptedRunner([_plan_for("proj_a", "Scheduled plan")])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    sched = ScheduleRunner(orch)

    store.upsert_schedule(
        schedule_id="sched-lock",
        name="Nightly beta",
        project_id="proj_b",
        cron_expr="0 9 * * *",
        mode="task",
        prompt="检查 alpha 依赖并更新",
    )

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/proj_b"):
        out = sched.execute_schedule("sched-lock")

    assert out["status"] == "ok"
    tid = out["task_id"]
    assert tid is not None
    task = store.get_task(tid)
    assert task is not None
    assert task.project_id == "proj_b"
    assert task.project_locked == 1
    assert task.plan is not None and task.plan["project_id"] == "proj_b"


def test_locked_task_pauses_when_project_removed_from_config(tmp_path: Path):
    cfg = _two_project_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class _NeverCalledRunner:
        def run_structured(self, **kwargs):
            raise AssertionError("runner must not be called when locked project is missing")

    # Remove proj_b from config
    trimmed_cfg = replace(cfg, projects={"proj_a": cfg.projects["proj_a"]})
    orch = Orchestrator(trimmed_cfg, store, notifier, runner=_NeverCalledRunner())

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-missing-lock",
        thread_id="r-missing-lock",
        project_id="proj_b",
        request_text="do work",
        preset=None,
        project_locked=True,
    )
    res = orch.run_plan_stage(t.id)
    assert res.status == "NEEDS_USER"
    assert res.project_id == "proj_b"
    assert "proj_b" in (res.last_question or "")
    assert "禁止自动切换" in (res.last_question or "")
