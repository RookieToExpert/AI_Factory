"""Offline unit & integration tests for orchestrator-level ReadOnlyGuard."""
from __future__ import annotations

from dataclasses import replace
import json
import logging
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from devflow.config import PipelineConfig, RoleConfig
from devflow.git_ops import TestReport
from devflow.pipeline import Orchestrator
from devflow.readonly_guard import ReadOnlyGuard, discover_git_roots
from devflow.runners import CLIRunner, CancelledError, ModelCapacityError, ProcessRegistry, RunResult
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, _make_cfg, _msg, _ok_plan


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "tracked.txt").write_text("original-v1\n", encoding="utf-8")
    (repo / "keep_tracked.txt").write_text("keep-me\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt", "keep_tracked.txt")
    _git(repo, "commit", "-m", "init commit")
    return _git(repo, "rev-parse", "HEAD")


def test_readonly_guard_reverts_tracked_untracked_and_commit_while_preserving_preexisting_untracked(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "repo"
    head_before = _init_git_repo(repo)
    preexisting = repo / "preexisting.txt"
    preexisting.write_text("keep-my-notes\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30)

    def fake_run_once(**kwargs):
        # 1. Modify tracked file and commit it (advances HEAD)
        (repo / "tracked.txt").write_text("mutated-in-commit\n", encoding="utf-8")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-m", "unauthorized commit")
        # 2. Modify another tracked file (unstaged)
        (repo / "keep_tracked.txt").write_text("dirty-unstaged\n", encoding="utf-8")
        # 3. Create new untracked files (top-level and nested)
        (repo / "evil_new.txt").write_text("should be deleted\n", encoding="utf-8")
        nested = repo / "tmp_sub" / "nested.txt"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("nested untracked\n", encoding="utf-8")
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=0.1,
            cli=role.cli,
            model=role.model,
            effort=role.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)

    res = runner.run_structured(
        task_id="T-RO-1",
        stage="plan",
        role_cfg=role,
        prompt="plan only",
        schema={"type": "object"},
        cwd=cfg.data_dir,
        add_dirs=[repo],
        read_only=True,
    )

    assert res.data == {"status": "ok"}
    v = res.readonly_violation
    assert v is not None
    assert v.fully_reverted is True
    assert v.role == "supervisor"
    assert v.cli == "agy"
    assert v.model == "gemini-4-neon-high"
    assert set(v.paths) >= {"tracked.txt", "keep_tracked.txt", "evil_new.txt", "tmp_sub/nested.txt"}

    # Repo reverted cleanly to head_before, new untracked deleted, preexisting untracked kept
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"
    assert (repo / "keep_tracked.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert not (repo / "evil_new.txt").exists()
    assert not (repo / "tmp_sub").exists()
    assert preexisting.exists()
    assert preexisting.read_text(encoding="utf-8") == "keep-my-notes\n"


def test_readonly_guard_no_change_records_no_violation(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "preexisting.txt").write_text("untouched\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30)

    def fake_run_once(**kwargs):
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=0.1,
            cli=role.cli,
            model=role.model,
            effort=role.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    res = runner.run_structured(
        task_id="T-RO-CLEAN",
        stage="plan",
        role_cfg=role,
        prompt="read only",
        schema={"type": "object"},
        cwd=repo,
        read_only=True,
    )
    assert res.readonly_violation is None
    assert (repo / "preexisting.txt").read_text(encoding="utf-8") == "untouched\n"


@pytest.mark.parametrize("exc_cls", [RuntimeError, CancelledError])
def test_readonly_guard_reverts_and_warns_even_when_runner_raises(tmp_path: Path, monkeypatch, caplog, exc_cls):
    repo = tmp_path / "repo"
    head_before = _init_git_repo(repo)
    (repo / "keep_untracked.txt").write_text("stay\n", encoding="utf-8")

    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("audit", "codex", "gpt-5.4", "high", 60, 30, 30)

    def fake_run_once(**kwargs):
        (repo / "tracked.txt").write_text("corrupted\n", encoding="utf-8")
        (repo / "bad_untracked.txt").write_text("oops\n", encoding="utf-8")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-m", "bad commit before crash")
        raise exc_cls("simulated failure")

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    with caplog.at_level(logging.WARNING, logger="devflow.runners"):
        with pytest.raises(exc_cls, match="simulated failure"):
            runner.run_structured(
                task_id="T-RO-ERR",
                stage="audit-r1",
                role_cfg=role,
                prompt="audit",
                schema={"type": "object"},
                cwd=repo,
                read_only=True,
            )

    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"
    assert not (repo / "bad_untracked.txt").exists()
    assert (repo / "keep_untracked.txt").read_text(encoding="utf-8") == "stay\n"
    assert any("Read-only violation reverted" in rec.message for rec in caplog.records)


def test_readonly_guard_wraps_all_failover_attempts_once(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    head_before = _init_git_repo(repo)

    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    fb = RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30)
    primary = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 60, 30, 30, fallback=(fb,))

    capture_calls = 0
    orig_capture = ReadOnlyGuard.capture

    def spy_capture(*args, **kwargs):
        nonlocal capture_calls
        capture_calls += 1
        return orig_capture(*args, **kwargs)

    monkeypatch.setattr(ReadOnlyGuard, "capture", classmethod(lambda cls, *a, **kw: spy_capture(*a, **kw)))

    attempts: list[str] = []

    def fake_run_once(*, role_cfg, **kwargs):
        attempts.append(role_cfg.model)
        if len(attempts) == 1:
            (repo / "tracked.txt").write_text("attempt-1-mutation\n", encoding="utf-8")
            raise ModelCapacityError("primary overloaded")
        (repo / "attempt2_new.txt").write_text("attempt-2-untracked\n", encoding="utf-8")
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    res = runner.run_structured(
        task_id="T-RO-FB",
        stage="plan",
        role_cfg=primary,
        prompt="plan",
        schema={"type": "object"},
        cwd=repo,
        read_only=True,
    )

    assert attempts == ["gemini-4-carbon-high", "gemini-4-neon-high"]
    assert capture_calls == 1
    assert res.readonly_violation is not None
    assert res.readonly_violation.fully_reverted is True
    assert set(res.readonly_violation.paths) == {"tracked.txt", "attempt2_new.txt"}
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"
    assert not (repo / "attempt2_new.txt").exists()


def test_readonly_guard_inactive_when_read_only_false(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    head_before = _init_git_repo(repo)
    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("dev", "codex", "gpt-5.4", "high", 60, 30, 30)

    def fake_run_once(**kwargs):
        (repo / "tracked.txt").write_text("legit-change\n", encoding="utf-8")
        (repo / "new_feature.py").write_text("print('hi')\n", encoding="utf-8")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-m", "legit commit")
        return RunResult(
            data={"status": "done"},
            raw_output="{}",
            duration_sec=0.1,
            cli=role.cli,
            model=role.model,
            effort=role.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    res = runner.run_structured(
        task_id="T-RW",
        stage="dev-r1",
        role_cfg=role,
        prompt="implement",
        schema={"type": "object"},
        cwd=repo,
        read_only=False,
    )

    assert res.readonly_violation is None
    assert _git(repo, "rev-parse", "HEAD") != head_before
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "legit-change\n"
    assert (repo / "new_feature.py").exists()


def test_readonly_guard_reports_modified_preexisting_untracked_and_restores_git_rm_cached(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    pre = repo / "pre.txt"
    pre.write_text("before-content\n", encoding="utf-8")

    guard = ReadOnlyGuard.capture([repo])
    # Agent mutates pre-existing untracked file AND runs `git rm --cached keep_tracked.txt`
    pre.write_text("after-content\n", encoding="utf-8")
    _git(repo, "rm", "--cached", "keep_tracked.txt")
    (repo / "brand_new.txt").write_text("remove-me\n", encoding="utf-8")

    violation = guard.verify_and_revert(role="supervisor", cli="agy", model="m", stage="plan")
    assert violation is not None
    assert violation.fully_reverted is False
    assert "pre.txt" in violation.unrecoverable_paths
    assert "keep_tracked.txt" in violation.paths
    assert "brand_new.txt" in violation.paths
    # Pre-existing untracked file was NOT deleted; newly created untracked WAS deleted;
    # tracked file removed from index WAS restored and NOT unlinked!
    assert pre.exists()
    assert not (repo / "brand_new.txt").exists()
    assert (repo / "keep_tracked.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert "无法恢复" in violation.format_warning("supervisor")


def test_discover_git_roots_deduplicates_worktree_and_skips_non_git_and_attachments(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    attachments_dir = data_dir / "attachments"
    attachments_dir.mkdir()

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    sub = repo / "subdir"
    sub.mkdir()
    wt = tmp_path / "wt-1"
    _git(repo, "worktree", "add", "-b", "feature/ro-test", str(wt))

    # Even if attachments_dir is inside a git repo, skip_dirs must exclude it
    repo_attach = repo / "attachments"
    repo_attach.mkdir()

    roots = discover_git_roots(
        [data_dir, repo, sub, wt, attachments_dir, repo_attach],
        skip_dirs=[attachments_dir, repo_attach],
    )
    assert roots == [repo.resolve(), wt.resolve()]


def test_readonly_guard_internal_error_never_breaks_main_flow(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg = _make_cfg(tmp_path / "data")
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30)

    monkeypatch.setattr("devflow.readonly_guard._run_git", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    monkeypatch.setattr(
        runner,
        "_run_once",
        lambda **kw: RunResult(
            data={"status": "ok"}, raw_output="{}", duration_sec=0.1, cli=role.cli, model=role.model, effort=role.effort
        ),
    )
    res = runner.run_structured(
        task_id="T-GUARD-ERR",
        stage="plan",
        role_cfg=role,
        prompt="plan",
        schema={"type": "object"},
        cwd=repo,
        read_only=True,
    )
    assert res.data == {"status": "ok"}
    assert res.readonly_violation is None


def test_pipeline_plan_review_revise_logs_event_and_notifies_on_readonly_violation(tmp_path: Path, monkeypatch):
    base = _make_cfg(tmp_path / "data")
    roles = dict(base.roles)
    roles["plan_reviewer"] = RoleConfig("plan_reviewer", "agy", "claude-opus-5-5-high", "high", 60)
    cfg = replace(
        base,
        roles=roles,
        pipeline=PipelineConfig(require_plan_approval=True, max_rework=2, merge_method="squash", plan_review=True),
    )
    mirror = cfg.repos_dir / "rayctl"
    head_before = _init_git_repo(mirror)

    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = CLIRunner(cfg, ProcessRegistry())

    outcomes = [
        _ok_plan(),
        {
            "status": "revise",
            "summary": "补充单测说明",
            "issues": [{"severity": "major", "point": "缺少单测", "evidence": "tracked.txt", "suggestion": "补充单测"}],
        },
        {**_ok_plan(), "title": "Add health flag (revised)", "review_responses": ["[采纳] #1 已补充"]},
    ]

    def fake_run_once(*, stage, role_cfg, **kwargs):
        if stage == "plan":
            (mirror / "tracked.txt").write_text("plan-wrote-file\n", encoding="utf-8")
            (mirror / "plan_extra.txt").write_text("extra\n", encoding="utf-8")
        elif stage == "plan-review":
            (mirror / "review_touch.txt").write_text("review-wrote\n", encoding="utf-8")
        elif stage == "plan-revise":
            (mirror / "tracked.txt").write_text("revise-commit\n", encoding="utf-8")
            _git(mirror, "add", "tracked.txt")
            _git(mirror, "commit", "-m", "revise unauthorized commit")
        data = outcomes.pop(0)
        return RunResult(
            data=data,
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=mirror):
        orch.handle_incoming(_msg("ro-plan-1", "rayctl add health flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="ro-plan-1", parent_id=None)
    assert task is not None
    # Stage must NOT fail due to readonly violation
    assert task.status == "AWAITING_GO"
    assert _git(mirror, "rev-parse", "HEAD") == head_before
    assert (mirror / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"
    assert not (mirror / "plan_extra.txt").exists()
    assert not (mirror / "review_touch.txt").exists()

    ro_events = [e for e in store.list_events(task.id) if e["kind"] == "readonly_violation"]
    assert len(ro_events) == 3
    stages = [json.loads(e["payload_json"])["stage"] for e in ro_events]
    assert stages == ["plan", "plan-review", "plan-revise"]
    first_payload = json.loads(ro_events[0]["payload_json"])
    assert first_payload["role"] == "supervisor"
    assert first_payload["cli"] == "agy"
    assert first_payload["fully_reverted"] is True
    assert first_payload["directories"] == [str(mirror.resolve())]
    assert set(first_payload["paths"]) == {"tracked.txt", "plan_extra.txt"}

    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert "⚠️ supervisor 在只读阶段修改了 2 个文件，已回滚" in plan_md
    assert "⚠️ plan_reviewer 在只读阶段修改了 1 个文件，已回滚" in plan_md
    assert "⚠️ supervisor 在只读阶段修改了 1 个文件，已回滚" in plan_md
    assert any("⚠️ supervisor 在只读阶段修改了 2 个文件，已回滚" in p["text"] for p in notifier.posts)
    assert any("⚠️ plan_reviewer 在只读阶段修改了 1 个文件，已回滚" in p["text"] for p in notifier.posts)


def test_pipeline_audit_stage_reverts_logs_event_and_notifies(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path / "data")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = CLIRunner(cfg, ProcessRegistry())

    task = store.create_task(
        chat_id="oc_test",
        root_message_id="ro-audit-1",
        thread_id=None,
        project_id="rayctl",
        request_text="rayctl audit test",
        preset=None,
    )
    wt = cfg.worktrees_dir / f"{task.id}-rayctl"
    head_before = _init_git_repo(wt)
    store.update_task(
        task.id,
        status="AUDITING",
        plan_json=json.dumps(_ok_plan(), ensure_ascii=False),
        branch_name="devflow/ro-audit",
        worktree_path=str(wt),
        base_sha=head_before,
        head_sha=head_before,
        pr_number=42,
        pr_url="https://github.com/o/r/pull/42",
        dev_round=1,
    )

    def fake_run_once(*, stage, role_cfg, **kwargs):
        if stage.startswith("audit"):
            (wt / "tracked.txt").write_text("audit-mutated\n", encoding="utf-8")
            (wt / "audit_tmp.txt").write_text("temp\n", encoding="utf-8")
            return RunResult(
                data={"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": []},
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )
        return RunResult(
            data={"status": "ok", "release_note": "ok", "risk_check": "low", "acceptance_checks": ["ok"]},
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with (
        patch("devflow.pipeline.commit_worktree_changes", return_value=(head_before, "diff", True)),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, head_before, head_before)),
        patch("devflow.pipeline.merge_pr_locked", return_value=head_before),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
        patch("devflow.pipeline.schedule_idle_reload"),
    ):
        final = orch.run_delivery_stages(task.id, start_stage="AUDITING")

    assert final.status == "DONE"
    assert (wt / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"
    assert not (wt / "audit_tmp.txt").exists()

    ro_events = [e for e in store.list_events(task.id) if e["kind"] == "readonly_violation"]
    assert len(ro_events) == 1
    assert ro_events[0]["stage"] == "AUDITING"
    payload = json.loads(ro_events[0]["payload_json"])
    assert payload["role"] == "audit"
    assert payload["fully_reverted"] is True
    assert set(payload["paths"]) == {"tracked.txt", "audit_tmp.txt"}
    assert any(
        p["role"] == "audit" and "⚠️ audit 在只读阶段修改了 2 个文件，已回滚" in p["text"]
        for p in notifier.posts
    )


def test_scheduler_inspect_reverts_logs_warning_and_appends_to_schedule_run_summary(
    tmp_path: Path, monkeypatch, caplog
):
    cfg = _make_cfg(tmp_path / "data")
    store = TaskStore(cfg.db_path)
    mirror = cfg.repos_dir / "rayctl"
    head_before = _init_git_repo(mirror)

    sent_chats: list[str] = []

    class _ChatNotifier(FakeNotifier):
        def __init__(self, feishu_cfg):
            super().__init__(feishu_cfg)
            self.enabled = True

        def send_chat(self, chat_id: str, text: str, dedup_key: str) -> str:
            sent_chats.append(text)
            return "msg-sched-1"

    notifier = _ChatNotifier(cfg.feishu)
    runner = CLIRunner(cfg, ProcessRegistry())

    def fake_run_once(*, role_cfg, **kwargs):
        (mirror / "tracked.txt").write_text("inspect-dirty\n", encoding="utf-8")
        return RunResult(
            data={"summary": "巡检完成：服务健康"},
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    monkeypatch.setattr(runner, "_run_once", fake_run_once)
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    store.upsert_schedule("daily-check", "每日巡检", "rayctl", "0 9 * * *", "inspect", "检查仓库状态")
    sched = ScheduleRunner(orch)

    with caplog.at_level(logging.WARNING, logger="devflow.scheduler"):
        with patch("devflow.scheduler.ensure_clean_mirror", return_value=mirror):
            out = sched.execute_schedule("daily-check")

    assert out["status"] == "ok"
    assert "⚠️ supervisor 在只读阶段修改了 1 个文件，已回滚" in out["summary"]
    assert any("⚠️ supervisor 在只读阶段修改了 1 个文件，已回滚" in msg for msg in sent_chats)
    assert any("inspect readonly violation" in rec.message for rec in caplog.records)
    assert _git(mirror, "rev-parse", "HEAD") == head_before
    assert (mirror / "tracked.txt").read_text(encoding="utf-8") == "original-v1\n"

    runs = store.list_schedule_runs("daily-check")
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"
    assert "⚠️ supervisor 在只读阶段修改了 1 个文件，已回滚" in runs[0]["summary"]
    # Scheduler inspect must not write into the tasks-scoped events table
    assert store.list_events("schedule-daily-check") == []
