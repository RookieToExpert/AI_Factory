"""Unit tests covering the deterministic state machine and all 6 anti-ping-pong circuit breakers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import pytest

from devflow.config import (
    AppConfig,
    BotConfig,
    FeishuConfig,
    PipelineConfig,
    ProjectConfig,
    ProxyConfig,
    RoleConfig,
)
from devflow.feishu import IncomingMessage, Notifier, _split_feishu_chunks, parse_message_text
from devflow.git_ops import TestReport
from devflow.pipeline import Orchestrator, _eligible_warm_dev_session, extract_preset
from devflow.runners import (
    CLIRunner,
    ModelCapacityError,
    ModelRateLimitError,
    ProcessRegistry,
    RunResult,
    quota_pool_key,
)
from devflow.store import TaskStore


class FakeNotifier(Notifier):
    def __init__(self, feishu_cfg: FeishuConfig) -> None:
        super().__init__(feishu_cfg, enabled=False)
        self.posts: list[dict] = []

    def post(self, *, role: str, parent_message_id: str, text: str, dedup_key: str, mention_owner: bool = False) -> None:
        self.posts.append({
            "role": role,
            "parent_message_id": parent_message_id,
            "text": text,
            "dedup_key": dedup_key,
            "mention_owner": mention_owner,
        })


class ScriptedRunner:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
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
    ):
        self.calls.append({
            "task_id": task_id,
            "stage": stage,
            "cli": role_cfg.cli,
            "effort": role_cfg.effort,
            "resume_session_id": resume_session_id,
        })
        if on_session_id and not resume_session_id:
            on_session_id("sess-123")
        data = self.responses.pop(0)
        return RunResult(
            data=data,
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=resume_session_id or "sess-123",
        )


class CapacityScriptedRunner:
    """Scripted pipeline runner that can pause development on capacity errors."""

    def __init__(self, responses: list[dict], dev_capacity: list[bool | None]) -> None:
        self.responses = list(responses)
        self.dev_capacity = list(dev_capacity)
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
            "prompt": prompt,
            "resume_session_id": resume_session_id,
        })
        if stage.startswith("dev-r") and self.dev_capacity:
            capacity = self.dev_capacity.pop(0)
            if capacity is not None:
                sid = f"sid-dev-{len(self.calls)}"
                if on_session_id:
                    on_session_id(sid)
                raise ModelCapacityError("at capacity", session_id=sid, had_progress=capacity)
        data = self.responses.pop(0)
        return RunResult(
            data=data,
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=resume_session_id or "sid-success",
        )


def _make_cfg(tmp_path: Path, *, notify_mode: str = "concise") -> AppConfig:
    bots = {
        r: BotConfig(role=r, name=r, env_file=tmp_path / f"{r}.env")
        for r in ("supervisor", "dev", "audit", "release")
    }
    return AppConfig(
        data_dir=tmp_path,
        env_path="/usr/bin:/bin",
        proxy=ProxyConfig(),
        feishu=FeishuConfig(chat_id="chat-1", owner_open_id="owner-1", require_mention=True, bots=bots, notify_mode=notify_mode),
        roles={
            "supervisor": RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60),
            "dev": RoleConfig("dev", "codex", "gpt-6.2-astra", "medium", 60),
            "audit": RoleConfig("audit", "codex", "gpt-6.2-sol", "high", 60),
            "release": RoleConfig("release", "codex", "gpt-6.1-terra", "low", 60),
        },
        effort_presets={"heavy": {"supervisor": "xhigh", "dev": "high"}},
        pipeline=PipelineConfig(require_plan_approval=True, max_rework=2, merge_method="squash"),
        projects={
            "rayctl": ProjectConfig(
                id="rayctl",
                label="rayctl",
                aliases=("rayctl",),
                repository="RookieToExpert/rayctl",
                default_branch="main",
                stack="Go",
                description="test",
                test_commands=(("go", "test", "./..."),),
                deploy={"type": "rayctl_ssh"},
            )
        },
    )


def _msg(mid: str, text: str, *, root_id=None, thread_id=None, mentioned=True) -> IncomingMessage:
    return IncomingMessage(
        message_id=mid,
        chat_id="chat-1",
        root_id=root_id,
        parent_id=root_id,
        thread_id=thread_id,
        sender_open_id="owner-1",
        text=text,
        mentioned_bot=mentioned,
    )


def _ok_plan(pid: str = "rayctl") -> dict:
    return {
        "status": "ok",
        "project_id": pid,
        "title": "Add health flag",
        "summary": "Add flag",
        "architecture_notes": "cmd/node.go",
        "files_to_change": ["cmd/node.go"],
        "implementation_steps": ["Add flag"],
        "acceptance_criteria": ["go test passes"],
        "risks": [],
        "question": "",
    }


def test_extract_preset():
    assert extract_preset("#heavy rayctl fix bug") == ("heavy", "rayctl fix bug")
    assert extract_preset("tudoulist add icon #fast") == ("fast", "tudoulist add icon")
    assert extract_preset("不支持的。#fast [图片]") == ("fast", "不支持的。 [图片]")
    assert extract_preset("rayctl list") == (None, "rayctl list")


def test_parse_post_rich_text_message():
    payload = (
        '{"title":"rayctl bug","content":[[{"tag":"at","user_id":"ou_1","text":"@supervisor"},'
        '{"tag":"text","text":"@_user_1 修复一下 "},{"tag":"a","text":"链接","href":"https://example.com"},'
        '{"tag":"img","image_key":"img_1"}]]}'
    )
    parsed = parse_message_text(payload, "post")
    assert "rayctl bug" in parsed
    assert "修复一下" in parsed
    assert "https://example.com" in parsed
    assert "[图片]" in parsed


def test_happy_path_plan_go_dev_audit_release(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _ok_plan(),
        {"status": "ok", "summary": "done", "changed_files": ["cmd/node.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "release_note": "Added health flag", "risk_check": "ok", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    wt = tmp_path / "wt1"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t1", "base111")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head222", "diff --git a b", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "✅ go test", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(42, "https://github.com/x/y/pull/42")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged333") as mock_merge,
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m1", "#heavy rayctl add health flag"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m1", parent_id=None)
        assert task is not None
        assert task.status == "AWAITING_GO"
        assert runner.calls[0]["effort"] == "xhigh"

        # User approves with `go`
        orch.handle_incoming(_msg("m2", "go", root_id="m1", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None
        assert task.status == "DONE"
        mock_merge.assert_called_once()
        # Verify all 4 personas spoke in the thread
        roles_posted = {p["role"] for p in notifier.posts}
        assert roles_posted == {"supervisor", "dev", "audit", "release"}


def test_circuit_breaker_max_rework_stops_ping_pong(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _ok_plan(),
        # Attempt 1
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "changes_requested", "summary": "bug1", "blocking_issues": ["fix bug1"], "non_blocking_notes": [], "question": ""},
        # Attempt 2 (rework 1)
        {"status": "ok", "summary": "r2", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "changes_requested", "summary": "bug2", "blocking_issues": ["fix bug2"], "non_blocking_notes": [], "question": ""},
        # Attempt 3 (rework 2 -> hits max_rework=2 -> MUST STOP)
        {"status": "ok", "summary": "r3", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "changes_requested", "summary": "bug3", "blocking_issues": ["still broken"], "non_blocking_notes": [], "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt2"
    wt.mkdir()
    diff_seq = [("h1", "diff1", "hash1"), ("h2", "diff2", "hash2"), ("h3", "diff3", "hash3")]

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t2", "base111")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=diff_seq),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(7, "https://github.com/x/y/pull/7")),
    ):
        orch.handle_incoming(_msg("m10", "rayctl fix x"))
        orch.handle_incoming(_msg("m11", "go", root_id="m10"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m10", parent_id=None)
        assert task is not None
        assert task.status == "NEEDS_USER"
        assert task.rework_count == 2
        assert "最大返工上限" in (task.last_question or "")
        assert notifier.posts[-1]["mention_owner"] is True


def test_circuit_breaker_identical_diff_aborts_immediately(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "changes_requested", "summary": "fix it", "blocking_issues": ["bug"], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "summary": "r2 same", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt3"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t3", "base111")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("h1", "same diff", "samehash")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(8, "https://github.com/x/y/pull/8")),
    ):
        orch.handle_incoming(_msg("m20", "rayctl fix y"))
        orch.handle_incoming(_msg("m21", "go", root_id="m20"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m20", parent_id=None)
        assert task is not None
        assert task.status == "NEEDS_USER"
        assert "重复改动熔断" in (task.last_question or "")
        # Audit should NOT have been called a 2nd time!
        assert len(runner.calls) == 4


def test_needs_user_pauses_and_resumes_with_answer(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        {**_ok_plan(), "status": "needs_user", "question": "请问目标环境是 d 还是 pt？"},
        _ok_plan(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner)

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("m30", "rayctl check cluster"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m30", parent_id=None)
        assert task is not None
        assert task.status == "NEEDS_USER"
        assert task.paused_stage == "PLANNING"

        # User answers -> resumes planning and lands in AWAITING_GO
        orch.handle_incoming(_msg("m31", "只查 d 环境", root_id="m30"))
        task = store.get_task(task.id)
        assert task is not None
        assert task.status == "AWAITING_GO"
        assert task.plan_session_id == "sess-123"
        assert runner.calls[1]["resume_session_id"] == "sess-123"
        assert len(task.user_notes) == 1
        assert task.user_notes[0]["text"] == "只查 d 环境"


def test_failed_tests_block_audit_approval(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    # A failed development-stage test skips audit, feeds the failure back to dev, then audits once.
    runner = ScriptedRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "ok", "summary": "r2", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "release_note": "done", "risk_check": "ok", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt4"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t4", "base111")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("h1", "d1", "hash1"), ("h2", "d2", "hash2")]),
        patch("devflow.pipeline.run_project_tests", side_effect=[TestReport(False, "FAIL", "fail log"), TestReport(True, "PASS", "ok")]),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(9, "https://github.com/x/y/pull/9")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="m999"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("m40", "rayctl fix test"))
        orch.handle_incoming(_msg("m41", "go", root_id="m40"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="m40", parent_id=None)
        assert task is not None
        assert task.status == "DONE"
        assert task.rework_count == 1
        assert sum(c["stage"].startswith("audit-") for c in runner.calls) == 1


def test_failover_notification_posts_to_feishu(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))
    task = store.create_task(
        chat_id="chat-1",
        root_message_id="m99",
        thread_id="t99",
        project_id="rayctl",
        request_text="test failover",
        preset=None,
    )
    cb = orch._make_failover_notifier(task, "dev", "dev-r1")
    cb(
        RoleConfig("dev", "codex", "gpt-6.2-astra", "medium", 60),
        RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60),
        "capacity",
    )
    assert len(notifier.posts) == 1
    assert notifier.posts[0]["role"] == "dev"
    assert "gpt-6.2-astra" in notifier.posts[0]["text"]
    assert "gpt-6.2-sol" in notifier.posts[0]["text"]


def test_codex_same_model_cooldown_resume_before_failover(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig(
        "dev", "codex", "gpt-6.2-astra", "medium", 60, 30, 30,
        fallback=(RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60, 30, 30),),
    )
    seen_calls: list[tuple[str, str | None]] = []

    def fake_run_once(*, role_cfg, resume_session_id=None, **kwargs):
        seen_calls.append((role_cfg.model, resume_session_id))
        if len(seen_calls) == 1:
            # First turn made real progress then hit capacity -> MUST resume SAME model & session!
            raise ModelCapacityError("at capacity", session_id="11111111-1111-1111-1111-111111111111", had_progress=True)
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli="codex",
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=resume_session_id,
        )

    failovers: list[tuple[str, str]] = []
    with (
        patch.object(runner, "_run_once", side_effect=fake_run_once),
        patch("devflow.runners.time.sleep") as mock_sleep,
    ):
        res = runner.run_structured(
            task_id="T-RES",
            stage="dev-r1",
            role_cfg=role,
            prompt="do work",
            schema={"type": "object"},
            cwd=tmp_path,
            on_failover=lambda a, b, _: failovers.append((a.model, b.model)),
        )
    assert res.model == "gpt-6.2-astra"
    assert seen_calls == [
        ("gpt-6.2-astra", None),
        ("gpt-6.2-astra", "11111111-1111-1111-1111-111111111111"),
    ]
    assert failovers == []
    mock_sleep.assert_called_once_with(8)


def test_codex_stepped_retries_and_primary_comeback(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig(
        "dev", "codex", "gpt-6.2-astra", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60, 30, 30),),
    )
    seen_calls: list[tuple[str, str, str | None]] = []

    def fake_run_once(*, stage, role_cfg, resume_session_id=None, **kwargs):
        seen_calls.append((stage, role_cfg.model, resume_session_id))
        # First 2 misses on primary (gpt-6.2-astra), next 2 misses on fallback (gpt-6.2-sol),
        # then comeback on primary succeeds!
        if len(seen_calls) <= 2:
            raise ModelCapacityError("at capacity", session_id="sid-primary", had_progress=False)
        if len(seen_calls) <= 4:
            raise ModelCapacityError("at capacity", session_id="sid-fallback", had_progress=False)
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli="codex",
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id="sid-comeback",
        )

    failovers: list[tuple[str, str]] = []
    with (
        patch.object(runner, "_run_once", side_effect=fake_run_once),
        patch("devflow.runners.time.sleep") as mock_sleep,
    ):
        res = runner.run_structured(
            task_id="T-COMEBACK",
            stage="dev-r1",
            role_cfg=role,
            prompt="do work",
            schema={"type": "object"},
            cwd=tmp_path,
            on_failover=lambda a, b, _: failovers.append((a.model, b.model)),
        )

    assert res.model == "gpt-6.2-astra"
    assert len(seen_calls) == 5
    assert [m for _, m, _ in seen_calls[:2]] == ["gpt-6.2-astra"] * 2
    assert [m for _, m, _ in seen_calls[2:4]] == ["gpt-6.2-sol"] * 2
    assert seen_calls[4] == ("dev-r1-comeback", "gpt-6.2-astra", None)
    assert failovers == [("gpt-6.2-astra", "gpt-6.2-sol"), ("gpt-6.2-sol", "gpt-6.2-astra")]
    sleep_args = [call.args[0] for call in mock_sleep.call_args_list]
    assert sleep_args == [15, 15, 60]


def test_warm_dev_session_ttl_and_model_guard(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    task = store.create_task(
        chat_id="c1", root_message_id="m_warm", thread_id="t_warm",
        project_id="rayctl", request_text="test", preset=None,
    )
    role = cfg.roles["dev"]
    now = datetime.now(timezone.utc)

    # Fresh (2 min ago) + same model -> reuse warm session
    t_warm = store.update_task(
        task.id,
        dev_session_id="sid-warm",
        dev_session_model=role.model,
        dev_session_at=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert _eligible_warm_dev_session(t_warm, role) == "sid-warm"

    # Stale (15 min ago) -> start clean fresh session
    t_cold = store.update_task(
        task.id,
        dev_session_at=(now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert _eligible_warm_dev_session(t_cold, role) is None

    # Different model -> start clean fresh session
    t_diff = store.update_task(
        task.id,
        dev_session_model="gpt-6.1-sol",
        dev_session_at=(now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert _eligible_warm_dev_session(t_diff, role) is None


def test_codex_resume_writer_lock_falls_back_to_fresh_session(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 60, 30, 30)
    seen_sids: list[str | None] = []

    def fake_run_once(*, role_cfg, resume_session_id=None, **kwargs):
        seen_sids.append(resume_session_id)
        if resume_session_id is not None:
            raise RuntimeError("Error: thread/resume: thread/resume failed: thread X already has an active writer (code -32600)")
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli="codex",
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id="sid-fresh",
        )

    with patch.object(runner, "_run_once", side_effect=fake_run_once):
        res = runner.run_structured(
            task_id="T-LOCK",
            stage="dev-r2",
            role_cfg=role,
            prompt="finish work",
            schema={"type": "object"},
            cwd=tmp_path,
            resume_session_id="sid-locked",
        )
    assert res.session_id == "sid-fresh"
    assert seen_sids == ["sid-locked", None]


def test_split_feishu_chunks_handles_long_plan():
    long_text = "\n".join(f"{i}. 这是一段很长的方案说明，覆盖容器版、macOS 版和 Windows 版同步更新。" for i in range(1, 220))
    assert len(long_text) > 7000
    chunks = _split_feishu_chunks(long_text, max_chars=3200)
    assert len(chunks) >= 3
    for idx, ch in enumerate(chunks, 1):
        assert ch.startswith(f"({idx}/{len(chunks)})\n")
        assert len(ch) <= 3220
    assert _split_feishu_chunks("short msg", max_chars=3200) == ["short msg"]


def test_feishu_notifier_retries_transient_but_not_audit_230028(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    notifier = Notifier(cfg.feishu, enabled=True)
    calls: list[str] = []

    def flaky_reply(parent_id, text, key):
        calls.append(key)
        if len(calls) < 3:
            raise RuntimeError("Feishu API /im/v1/messages/m1/reply HTTP 502: bad gateway")
        return "om_ok"

    with (
        patch.object(notifier._bots["supervisor"], "reply_thread", side_effect=flaky_reply),
        patch("devflow.feishu.time.sleep") as mock_sleep,
    ):
        notifier.post(role="supervisor", parent_message_id="m1", text="hello", dedup_key="k1")
    assert calls == ["k1", "k1", "k1"]
    assert [c.args[0] for c in mock_sleep.call_args_list] == [1, 3]

    # Deterministic 230028 must NOT sleep/retry; it posts the concise fallback once
    audit_calls: list[tuple[str, str]] = []

    def audit_reject(parent_id, text, key):
        audit_calls.append((key, text))
        if key == "k2":
            raise RuntimeError('Feishu API /im/v1/messages/m1/reply HTTP 400: {"code":230028,"msg":"audit"}')
        return "om_fb"

    with (
        patch.object(notifier._bots["supervisor"], "reply_thread", side_effect=audit_reject),
        patch("devflow.feishu.time.sleep") as mock_sleep2,
    ):
        notifier.post(role="supervisor", parent_message_id="m1", text="sensitive", dedup_key="k2")
    assert [k for k, _ in audit_calls] == ["k2", "k2-audit-fallback"]
    mock_sleep2.assert_not_called()


def test_brief_plan_card_is_concise(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=ScriptedRunner([]))
    task = store.create_task(
        chat_id="c1", root_message_id="m_p", thread_id="t_p",
        project_id="rayctl", request_text="test", preset=None,
    )
    huge_plan = {
        **_ok_plan(),
        "architecture_notes": "内部细节 X-Relay-Token=abc " * 300,
        "implementation_steps": [f"{i}. 第一句概括步骤 {i}。" + "冗长代码细节" * 40 for i in range(1, 12)],
        "acceptance_criteria": [f"验收 {i}。" + "细节" * 40 for i in range(1, 8)],
        "risks": [f"风险 {i}。" + "细节" * 40 for i in range(1, 6)],
    }
    brief = orch._format_plan_card_brief(task, huge_plan, 12.3, "claude-opus-5-5-high", "high")
    assert len(brief) < 2000
    assert "X-Relay-Token" not in brief
    assert "plan.md" in brief


def _delivery_patches(tmp_path: Path, *, commits: list[tuple[str, str, str]]):
    wt = tmp_path / "worktree"
    wt.mkdir()
    stack = ExitStack()
    stack.enter_context(patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"))
    stack.enter_context(patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/task", "base111")))
    stack.enter_context(patch("devflow.pipeline.commit_worktree_changes", side_effect=commits))
    stack.enter_context(patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "PASS", "ok")))
    stack.enter_context(patch("devflow.pipeline.push_and_upsert_pr", return_value=(7, "https://github.com/x/y/pull/7")))
    stack.enter_context(patch("devflow.pipeline.verify_release_checkout"))
    stack.enter_context(patch("devflow.pipeline.verify_and_clean_worktree", return_value=""))
    stack.enter_context(patch("devflow.pipeline.merge_pr_locked", return_value="merge999"))
    stack.enter_context(patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"))
    stack.enter_context(patch("devflow.pipeline.remove_worktree"))
    return stack


def test_capacity_pauses_keep_round_one_and_retry_full_plan(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = CapacityScriptedRunner(
        [
            _ok_plan(),
            {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
            {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
            {"status": "ok", "release_note": "done", "risk_check": "ok", "question": ""},
        ],
        [False, False, False],
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    with _delivery_patches(tmp_path, commits=[("h1", "d1", "hash1")]):
        orch.handle_incoming(_msg("cap-a-1", "rayctl fix capacity"))
        orch.handle_incoming(_msg("cap-a-2", "go", root_id="cap-a-1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="cap-a-1", parent_id=None)
        assert task is not None and task.status == "NEEDS_USER"
        assert task.dev_round == 0
        assert task.dev_session_id is None

        for idx in range(3):
            orch.handle_incoming(_msg(f"cap-a-resume-{idx}", "继续", root_id="cap-a-1"))
            task = store.get_task(task.id)
            assert task is not None
            if idx < 2:
                assert task.status == "NEEDS_USER"
                assert task.dev_round == 0
                assert task.dev_session_id is None
        assert task.status == "DONE"
        assert task.dev_round == 1
        assert [c["stage"] for c in runner.calls if c["stage"].startswith("dev-")] == ["dev-r1"] * 4
        assert [c["stage"] for c in runner.calls if c["stage"].startswith("audit-")] == ["audit-r1"]
        dev_starts = [p["dedup_key"] for p in notifier.posts if p["role"] == "dev" and "开始第 1 轮" in p["text"]]
        assert len(dev_starts) == 4 and len(set(dev_starts)) == 4
        assert "已批准的架构方案" in runner.calls[2]["prompt"]


def test_capacity_after_audit_rework_retries_same_second_round(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = CapacityScriptedRunner(
        [
            _ok_plan(),
            {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
            {"status": "changes_requested", "summary": "fix", "blocking_issues": ["bug"], "non_blocking_notes": [], "question": ""},
            {"status": "ok", "summary": "r2", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
            {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
            {"status": "ok", "release_note": "done", "risk_check": "ok", "question": ""},
        ],
        [None, False],
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    with _delivery_patches(tmp_path, commits=[("h1", "d1", "hash1"), ("h2", "d2", "hash2")]):
        orch.handle_incoming(_msg("cap-b-1", "rayctl fix rework"))
        orch.handle_incoming(_msg("cap-b-2", "go", root_id="cap-b-1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="cap-b-1", parent_id=None)
        assert task is not None and task.status == "NEEDS_USER"
        assert task.rework_count == 1
        assert task.dev_round == 1
        orch.handle_incoming(_msg("cap-b-3", "继续", root_id="cap-b-1"))
        task = store.get_task(task.id)
        assert task is not None and task.status == "DONE"
        assert task.dev_round == 2
        assert [c["stage"] for c in runner.calls if c["stage"].startswith("dev-")] == ["dev-r1", "dev-r2", "dev-r2"]


def test_progress_capacity_keeps_session_but_not_round(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = CapacityScriptedRunner(
        [
            _ok_plan(),
            {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
            {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
            {"status": "ok", "release_note": "done", "risk_check": "ok", "question": ""},
        ],
        [True],
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    with _delivery_patches(tmp_path, commits=[("h1", "d1", "hash1")]):
        orch.handle_incoming(_msg("cap-c-1", "rayctl keep session"))
        orch.handle_incoming(_msg("cap-c-2", "go", root_id="cap-c-1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="cap-c-1", parent_id=None)
        assert task is not None and task.status == "NEEDS_USER"
        assert task.dev_round == 0
        assert task.dev_session_id == "sid-dev-2"
        orch.handle_incoming(_msg("cap-c-3", "继续", root_id="cap-c-1"))
        assert runner.calls[2]["resume_session_id"] == "sid-dev-2"
        assert "继续当前工作区" in runner.calls[2]["prompt"]
        task = store.get_task(task.id)
        assert task is not None and task.status == "DONE" and task.dev_round == 1


def test_run_structured_preserves_any_prior_progress_in_final_capacity_error(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    role = RoleConfig(
        "dev", "codex", "gpt-6.2-astra", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60, 30, 30),),
    )
    calls = 0

    def fake_run_once(*, role_cfg, **kwargs):
        nonlocal calls
        calls += 1
        raise ModelCapacityError("at capacity", session_id=f"sid-{calls}", had_progress=(calls == 1))

    with patch.object(runner, "_run_once", side_effect=fake_run_once), patch("devflow.runners.time.sleep"):
        with pytest.raises(ModelCapacityError) as caught:
            runner.run_structured(
                task_id="T-PROGRESS",
                stage="dev-r1",
                role_cfg=role,
                prompt="do work",
                schema={"type": "object"},
                cwd=tmp_path,
            )
    assert calls == 7
    assert caught.value.had_progress is True


def test_rate_limit_429_halts_same_cli_storm_and_allows_cross_cli_failover(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())

    # Same-CLI codex fallbacks MUST NOT retry or failover when 429 rate-limit hits
    same_cli_role = RoleConfig(
        "dev", "codex", "gpt-6.2-astra", "high", 60, 30, 30,
        fallback=(
            RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60, 30, 30),
            RoleConfig("dev", "codex", "gpt-6-astra", "high", 60, 30, 30),
        ),
    )
    seen_same: list[str] = []

    def fail_429(*, role_cfg, **kwargs):
        seen_same.append(f"{role_cfg.cli}/{role_cfg.model}")
        raise ModelRateLimitError("429 Too Many Requests", session_id="sid-429", had_progress=False)

    with patch.object(runner, "_run_once", side_effect=fail_429), patch("devflow.runners.time.sleep") as mock_sleep:
        with pytest.raises(ModelRateLimitError):
            runner.run_structured(
                task_id="T-429",
                stage="dev-r1",
                role_cfg=same_cli_role,
                prompt="do work",
                schema={"type": "object"},
                cwd=tmp_path,
            )
    assert seen_same == ["codex/gpt-6.2-astra"]
    mock_sleep.assert_not_called()

    runner.cooldowns.clear_all()
    # Cross-CLI fallback (codex -> agy) IS allowed after codex hits 429
    cross_cli_role = RoleConfig(
        "dev", "codex", "gpt-6.2-astra", "high", 60, 30, 30,
        fallback=(
            RoleConfig("dev", "codex", "gpt-6.2-sol", "high", 60, 30, 30),
            RoleConfig("dev", "agy", "gemini-4-neon-high", "high", 60, 30, 30),
        ),
    )
    seen_cross: list[str] = []

    def cross_run(*, role_cfg, **kwargs):
        seen_cross.append(f"{role_cfg.cli}/{role_cfg.model}")
        if role_cfg.cli == "codex":
            raise ModelRateLimitError("429 Too Many Requests", had_progress=False)
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    with patch.object(runner, "_run_once", side_effect=cross_run), patch("devflow.runners.time.sleep") as mock_sleep2:
        res = runner.run_structured(
            task_id="T-429-CROSS",
            stage="dev-r1",
            role_cfg=cross_cli_role,
            prompt="do work",
            schema={"type": "object"},
            cwd=tmp_path,
        )
    assert res.cli == "agy"
    assert seen_cross == ["codex/gpt-6.2-astra", "agy/gemini-4-neon-high"]
    mock_sleep2.assert_not_called()


def test_quota_pool_key_branches():
    assert quota_pool_key("agy", "gemini-4-carbon-high") == "agy:gemini"
    assert quota_pool_key("agy", "gemini-4-neon-high") == "agy:gemini"
    assert quota_pool_key("agy", "claude-opus-5-5-high") == "agy:claude_gpt"
    assert quota_pool_key("agy", "gpt-6.3-astra") == "agy:claude_gpt"
    assert quota_pool_key("agy", "other-model") == "agy:other-model"
    assert quota_pool_key("codex", "gpt-6.2-astra") == "codex"
    assert quota_pool_key("codex", "gpt-6.2-sol") == "codex"
    assert quota_pool_key("claude", "claude-opus-5-5") == "claude"


def test_quota_pool_level_failover_across_and_within_agy_pools(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())

    # 1. agy/gemini rate-limited -> fails over to agy/claude (different quota pool!)
    cross_pool_role = RoleConfig(
        "supervisor", "agy", "gemini-4-carbon-high", "high", 60, 30, 30,
        fallback=(
            RoleConfig("supervisor", "agy", "claude-opus-5-5-high", "high", 60, 30, 30),
            RoleConfig("supervisor", "codex", "gpt-6.3-astra", "high", 60, 30, 30),
        ),
    )
    seen_cross_pool: list[str] = []
    failover_pairs: list[tuple[str, str]] = []

    def run_cross_pool(*, role_cfg, **kwargs):
        seen_cross_pool.append(f"{role_cfg.cli}/{role_cfg.model}")
        if role_cfg.model == "gemini-4-carbon-high":
            raise ModelRateLimitError("RESOURCE_EXHAUSTED: quota exceeded", had_progress=False)
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    with patch.object(runner, "_run_once", side_effect=run_cross_pool), patch("devflow.runners.time.sleep") as mock_sleep:
        res = runner.run_structured(
            task_id="T-POOL-1",
            stage="plan",
            role_cfg=cross_pool_role,
            prompt="plan",
            schema={"type": "object"},
            cwd=tmp_path,
            on_failover=lambda cur, nxt, _reason: failover_pairs.append(
                (f"{cur.cli}/{cur.model}", f"{nxt.cli}/{nxt.model}")
            ),
        )
    assert res.cli == "agy" and res.model == "claude-opus-5-5-high"
    assert seen_cross_pool == ["agy/gemini-4-carbon-high", "agy/claude-opus-5-5-high"]
    assert failover_pairs == [("agy/gemini-4-carbon-high", "agy/claude-opus-5-5-high")]
    mock_sleep.assert_not_called()

    runner.cooldowns.clear_all()
    # 2. agy/gemini rate-limited -> same-pool agy/gemini-4-neon-high MUST be skipped
    same_pool_only_role = RoleConfig(
        "supervisor", "agy", "gemini-4-carbon-high", "high", 60, 30, 30,
        fallback=(
            RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30),
        ),
    )
    seen_same_pool: list[str] = []

    def fail_gemini(*, role_cfg, **kwargs):
        seen_same_pool.append(f"{role_cfg.cli}/{role_cfg.model}")
        raise ModelRateLimitError("quota_exceeded", had_progress=False)

    with patch.object(runner, "_run_once", side_effect=fail_gemini), patch("devflow.runners.time.sleep") as mock_sleep2:
        with pytest.raises(ModelRateLimitError):
            runner.run_structured(
                task_id="T-POOL-2",
                stage="plan",
                role_cfg=same_pool_only_role,
                prompt="plan",
                schema={"type": "object"},
                cwd=tmp_path,
            )
    assert seen_same_pool == ["agy/gemini-4-carbon-high"]
    mock_sleep2.assert_not_called()

    runner.cooldowns.clear_all()
    # 3. agy/gemini rate-limited -> skips agy/gemini-4-neon-high and jumps directly to agy/claude-opus-5-5-high;
    #    then if claude also hits rate-limit -> skips agy/gpt (same claude_gpt pool) and hits codex
    full_chain_role = RoleConfig(
        "supervisor", "agy", "gemini-4-carbon-high", "high", 60, 30, 30,
        fallback=(
            RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30),
            RoleConfig("supervisor", "agy", "claude-opus-5-5-high", "high", 60, 30, 30),
            RoleConfig("supervisor", "agy", "gpt-6.3-astra", "high", 60, 30, 30),
            RoleConfig("supervisor", "codex", "gpt-6.3-astra", "high", 60, 30, 30),
        ),
    )
    seen_chain: list[str] = []

    def run_chain(*, role_cfg, **kwargs):
        seen_chain.append(f"{role_cfg.cli}/{role_cfg.model}")
        if role_cfg.cli == "agy":
            raise ModelRateLimitError("RESOURCE_EXHAUSTED", had_progress=False)
        return RunResult(
            data={"status": "ok"},
            raw_output="{}",
            duration_sec=1.0,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
        )

    with patch.object(runner, "_run_once", side_effect=run_chain), patch("devflow.runners.time.sleep"):
        res_chain = runner.run_structured(
            task_id="T-POOL-3",
            stage="plan",
            role_cfg=full_chain_role,
            prompt="plan",
            schema={"type": "object"},
            cwd=tmp_path,
        )
    assert res_chain.cli == "codex" and res_chain.model == "gpt-6.3-astra"
    assert seen_chain == [
        "agy/gemini-4-carbon-high",
        "agy/claude-opus-5-5-high",
        "codex/gpt-6.3-astra",
    ]


@pytest.mark.parametrize("err_text", ["RESOURCE_EXHAUSTED", "Quota Exceeded", "quota_exceeded"])
def test_exec_detects_quota_rate_limit_markers_in_agy_error_result(tmp_path: Path, err_text: str):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"print(json.dumps({{'event': 'result', 'result': {{'status': 'ERROR', 'error': {err_text!r}}}}}), flush=True)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    runner = CLIRunner(_make_cfg(tmp_path), ProcessRegistry())
    with pytest.raises(ModelRateLimitError):
        runner._exec(
            task_id="T-RL-MARKER",
            argv=[str(fake_agy)],
            cwd=tmp_path,
            env={},
            timeout_sec=15,
            idle_timeout_sec=10,
            heartbeat_sec=0,
            live_log=tmp_path / "agy.live.log",
        )


def test_codex_argv_disables_apps_and_service_tier_is_opt_in(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    captured_argvs: list[list[str]] = []

    def fake_exec(*, argv, **kwargs):
        captured_argvs.append(list(argv))
        return 0, '{"status": "ok"}', ""

    schema_file = tmp_path / "schema.json"
    schema_file.write_text('{"type": "object"}', encoding="utf-8")
    out_file = tmp_path / "out.json"
    live_log = tmp_path / "live.log"

    default_role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high")
    priority_role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", service_tier="priority")

    with patch.object(runner, "_exec", side_effect=fake_exec):
        runner._run_codex(
            task_id="T-ARGV1",
            role_cfg=default_role,
            prompt="hello",
            schema_file=schema_file,
            out_file=out_file,
            cwd=tmp_path,
            read_only=False,
            env={},
            live_log=live_log,
        )
        runner._run_codex(
            task_id="T-ARGV2",
            role_cfg=priority_role,
            prompt="hello",
            schema_file=schema_file,
            out_file=out_file,
            cwd=tmp_path,
            read_only=False,
            env={},
            live_log=live_log,
            resume_session_id="11111111-1111-1111-1111-111111111111",
        )

    assert "--disable" in captured_argvs[0] and "apps" in captured_argvs[0]
    assert not any("service_tier=" in a for a in captured_argvs[0])
    assert "--disable" in captured_argvs[1] and "apps" in captured_argvs[1]
    assert 'service_tier="priority"' in captured_argvs[1]


def test_rate_limit_in_developing_preserves_round_and_session(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class _RateLimitRunner(ScriptedRunner):
        def run_structured(self, **kwargs):
            if kwargs["stage"].startswith("dev-"):
                if kwargs.get("on_session_id"):
                    kwargs["on_session_id"]("sid-rl")
                raise ModelRateLimitError("429 Too Many Requests", session_id="sid-rl", had_progress=False)
            return super().run_structured(**kwargs)

    runner = _RateLimitRunner([_ok_plan()])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-rl"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t-rl", "base1")),
    ):
        orch.handle_incoming(_msg("rl-1", "rayctl fix rl"))
        orch.handle_incoming(_msg("rl-2", "go", root_id="rl-1"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="rl-1", parent_id=None)
    assert task is not None
    assert task.status == "NEEDS_USER"
    assert task.paused_stage == "DEVELOPING"
    assert task.dev_round == 0
    assert task.dev_session_id is None
    assert "429" in (task.last_question or "")


@pytest.mark.parametrize("backend", ["exec", "app_server"])
@pytest.mark.parametrize("fallback_cli", ["codex", "claude"])
def test_release_isolation_survives_capacity_retries(tmp_path, monkeypatch, backend, fallback_cli):
    runner = CLIRunner(_make_cfg(tmp_path), ProcessRegistry())
    role = RoleConfig(
        "release", "codex", "primary", "high", 60, 30, 30,
        fallback=(RoleConfig("release", fallback_cli, "backup", "high", 60, 30, 30),),
    )
    attempts = []

    def run_attempt(*, artifact_dir, live_log, **kwargs):
        import re as _re
        assert artifact_dir.is_dir()
        assert str(artifact_dir) in kwargs["prompt"]
        assert _re.match(r"^\d{8}-\d{6}-", live_log.name)
        attempts.append(_re.sub(r"^\d{8}-\d{6}-", "", live_log.name))
        if len(attempts) < 5:
            raise ModelCapacityError("at capacity", session_id="sid", had_progress=False)
        return "{}", {}, "sid"

    monkeypatch.setattr(runner, "_resolve_codex_backend", lambda: backend)
    if backend == "exec":
        monkeypatch.setattr(runner, "_run_codex", run_attempt)
    else:
        from types import SimpleNamespace
        server = SimpleNamespace(run_turn=run_attempt)
        monkeypatch.setattr(runner, "_get_codex_app_server", lambda: server)
    monkeypatch.setattr("devflow.runners.time.sleep", lambda _: None)
    monkeypatch.setattr(runner, "_run_claude", lambda **kw: pytest.fail("unisolated fallback"))
    args = dict(task_id="T", stage="release", role_cfg=role, prompt="verify", schema={}, cwd=tmp_path)
    stages = ["release", "release-r1"]
    if fallback_cli == "codex":
        runner.run_structured(**args)
        stages.extend(["release-fb1", "release-fb1-r1", "release-comeback"])
    else:
        with pytest.raises(RuntimeError, match="发布验收需要"):
            runner.run_structured(**args)
    assert attempts == [f"{stage}-codex.live.log" for stage in stages]


def test_release_isolation_supports_agy_backend(tmp_path, monkeypatch):
    runner = CLIRunner(_make_cfg(tmp_path), ProcessRegistry())
    role = RoleConfig("release", "agy", "gemini-4-hydrogen-high", "high", 60, 30, 30)
    seen = {}

    def fake_run_agy(*, add_dirs, prompt, **kwargs):
        seen["add_dirs"] = list(add_dirs)
        seen["prompt"] = prompt
        assert len(add_dirs) == 1 and add_dirs[0].is_dir()
        assert str(add_dirs[0]) in prompt
        return "{}", {"status": "ok"}, "agy-sid"

    monkeypatch.setattr(runner, "_run_agy", fake_run_agy)
    res = runner.run_structured(
        task_id="T-AGY", stage="release", role_cfg=role, prompt="verify", schema={}, cwd=tmp_path
    )
    assert res.cli == "agy"
    assert seen.get("add_dirs")


def test_task_store_connect_closes_sqlite_connections(tmp_path):
    import sqlite3

    store = TaskStore(tmp_path / "state.db")
    with store._connect() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_agy_step_update_tool_output_does_not_trigger_false_capacity_abort(tmp_path):
    from devflow.runners import _resolve_agy_model

    # Verify gemini-4-carbon xhigh/max clamps safely to high
    assert _resolve_agy_model("gemini-4-carbon-high", "xhigh") == ("gemini-4-carbon-high", None)
    assert _resolve_agy_model("gemini-4-carbon", "max") == ("gemini-4-carbon-high", None)

    # Create a fake `agy` executable that emits a step_update containing historical
    # Codex capacity/429 log text in tool_info.output, pauses >3.5s (longer than
    # the 3s capacity grace window), and then finishes with status=SUCCESS.
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'c1'}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {\n"
        "    'conversation_id': 'c1', 'step_index': 1, 'state': 'DONE', 'step_type': 'tool',\n"
        "    'tool_name': 'run_command', 'tool_info': {'output': 'error.message=Selected model is at capacity. 429 Too Many Requests'}\n"
        "}}), flush=True)\n"
        "time.sleep(3.5)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'SUCCESS', 'response': '{\"ok\": true}'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    runner = CLIRunner(_make_cfg(tmp_path), ProcessRegistry())
    live_log = tmp_path / "agy.live.log"
    rc, stdout, _ = runner._exec(
        task_id="T-CAP-FP",
        argv=[str(fake_agy)],
        cwd=tmp_path,
        env={},
        timeout_sec=20,
        idle_timeout_sec=15,
        heartbeat_sec=0,
        live_log=live_log,
    )
    assert rc == 0
    assert '"status": "SUCCESS"' in stdout



def test_run_agy_respects_read_only_flag(tmp_path, monkeypatch):
    runner = CLIRunner(_make_cfg(tmp_path), ProcessRegistry())
    role = RoleConfig("supervisor", "agy", "gemini-4-neon-high", "high", 60, 30, 30)
    captured_argvs: list[list[str]] = []

    def fake_exec(*, argv, **kwargs):
        captured_argvs.append(list(argv))
        return 0, '{"event":"result","result":{"status":"OK","structured_output":{"status":"ok"}}}\n', ""

    monkeypatch.setattr(runner, "_exec", fake_exec)
    schema_file = tmp_path / "schema.json"
    schema_file.write_text("{}", encoding="utf-8")

    runner._run_agy(
        task_id="T-RO",
        role_cfg=role,
        prompt="inspect only",
        schema_file=schema_file,
        cwd=tmp_path,
        add_dirs=[],
        read_only=True,
        env={},
        live_log=tmp_path / "ro.log",
    )
    runner._run_agy(
        task_id="T-RW",
        role_cfg=role,
        prompt="write allowed",
        schema_file=schema_file,
        cwd=tmp_path,
        add_dirs=[],
        read_only=False,
        env={},
        live_log=tmp_path / "rw.log",
    )

    ro_argv, rw_argv = captured_argvs
    assert "--dangerously-skip-permissions" in ro_argv
    assert "--disable-slash-commands" in ro_argv
    assert "--mode" not in ro_argv

    assert "--dangerously-skip-permissions" in rw_argv
    assert "--disable-slash-commands" in rw_argv
    assert "--mode" not in rw_argv


def test_audit_test_override_persists_consistently_and_stage_isolation_no_tokens(tmp_path: Path):
    """Audit test-failure override must persist `changes_requested` to tasks & events, isolate release review, and redact test_runs."""
    import json

    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    # Audit model mistakenly approves even though independent tests failed on AUDITING resume
    runner = ScriptedRunner([
        {"status": "approved", "summary": "looks good to me", "blocking_issues": [], "non_blocking_notes": ["minor"]},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    wt = cfg.worktrees_dir / "DF-AUD-001-rayctl"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
    plan_obj = {"title": "Fix", "summary": "S", "project_id": "rayctl", "files_to_change": ["a.py"], "implementation_steps": ["edit"], "acceptance_criteria": ["pass"], "risks": []}
    task = store.create_task(chat_id="c", root_message_id="m_aud_ov", thread_id="m_aud_ov", project_id="rayctl", request_text="fix", preset=None)
    store.update_task(
        task.id,
        status="NEEDS_USER",
        paused_stage="AUDITING",
        worktree_path=str(wt),
        branch_name="devflow/test",
        base_sha="1111111111111111",
        head_sha="2222222222222222",
        pr_number=5,
        pr_url="https://github.com/RookieToExpert/rayctl/pull/5",
        rework_count=cfg.pipeline.max_rework,  # stop at NEEDS_USER after single audit override
        dev_round=1,
        plan_json=json.dumps(plan_obj, ensure_ascii=False),
    )

    failing_report = TestReport(
        passed=False,
        summary="❌ `pytest` (rc=1)",
        output="FAILED test_a.py\napi_key=secret_token_999\nsk-proj1234567890abcdef9876\n",
        exit_code=1,
        commands=[{"command": "pytest", "exit_code": 1, "passed": False}],
    )

    with (
        patch("devflow.pipeline.commit_worktree_changes", return_value=("2222222222222222", "+x=1\n", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=failing_report),
    ):
        orch.run_delivery_stages(task.id, start_stage="AUDITING")

    updated = store.get_task(task.id)
    assert updated is not None
    assert updated.audit_review is not None
    assert updated.audit_review["status"] == "changes_requested"
    assert updated.audit_review["final_verdict"] == "changes_requested"
    assert updated.audit_review["model_verdict"] == "approved"
    assert updated.audit_review["overridden_by_tests"] is True
    assert updated.audit_review["test_passed"] is False
    assert updated.last_review["status"] == "changes_requested"

    # Zero token pollution in review JSON columns
    for raw_col in (updated.last_review_json or "", updated.audit_review_json or ""):
        assert "_meta" not in raw_col
        assert "total_tokens" not in raw_col
        assert "input_tokens" not in raw_col

    # Events table also recorded the final overridden verdict, never `approved`
    audit_events = [ev for ev in store.list_events(task.id) if ev["stage"] == "AUDITING"]
    assert any(ev["kind"] == "changes_requested" for ev in audit_events)
    assert not any(ev["kind"] == "approved" for ev in audit_events)

    # Independent test run evidence recorded and sanitized
    assert len(updated.test_runs) == 1
    tr = updated.test_runs[0]
    assert tr["passed"] is False and tr["exit_code"] == 1
    assert tr["commands"][0]["command"] == "pytest"
    assert "secret_token_999" not in tr["output_tail"]
    assert "sk-proj1234567890abcdef9876" not in tr["output_tail"]
    assert "[REDACTED]" in tr["output_tail"]


def test_release_review_does_not_overwrite_audit_review(tmp_path: Path):
    import json

    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        {
            "status": "changes_requested",
            "project_kind": "web",
            "risk_check": "实测接口返回 500",
            "acceptance_checks": ["GET /healthz -> 500"],
            "blocking_issues": ["修复 /healthz 500 错误"],
            "release_note": "",
            "question": "",
        }
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    wt = cfg.worktrees_dir / "DF-REL-001-rayctl"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
    plan_obj = {"title": "Fix", "summary": "S", "project_id": "rayctl", "files_to_change": ["a.py"], "implementation_steps": ["edit"], "acceptance_criteria": ["pass"], "risks": []}
    task = store.create_task(chat_id="c", root_message_id="m_rel_iso", thread_id="m_rel_iso", project_id="rayctl", request_text="fix", preset=None)
    wt_real = cfg.worktrees_dir / f"{task.id}-rayctl"
    wt.rename(wt_real)
    audit_saved = {"status": "approved", "final_verdict": "approved", "model_verdict": "approved", "stage": "AUDITING", "source": "audit", "summary": "audit ok"}
    store.update_task(
        task.id,
        status="RELEASING",
        worktree_path=str(wt_real),
        branch_name="devflow/test",
        base_sha="1111111111111111",
        head_sha="2222222222222222",
        pr_number=9,
        pr_url="https://github.com/RookieToExpert/rayctl/pull/9",
        rework_count=cfg.pipeline.max_rework,
        dev_round=1,
        plan_json=json.dumps(plan_obj, ensure_ascii=False),
        audit_review_json=json.dumps(audit_saved, ensure_ascii=False),
        last_review_json=json.dumps(audit_saved, ensure_ascii=False),
    )

    with (
        patch("devflow.pipeline.verify_release_checkout", return_value=None),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "2222222222222222", "1111111111111111")),
        patch("devflow.pipeline.get_diff_between", return_value="+ok\n"),
    ):
        orch.run_delivery_stages(task.id, start_stage="RELEASING")

    updated = store.get_task(task.id)
    assert updated is not None
    assert updated.audit_review["summary"] == "audit ok"  # Preserved untouched!
    assert updated.release_review["status"] == "changes_requested"
    assert updated.release_review["blocking_issues"] == ["修复 /healthz 500 错误"]
    assert updated.last_review["source"] == "release_acceptance"
    assert "_meta" not in (updated.release_review_json or "")
    assert "total_tokens" not in (updated.release_review_json or "")


def test_terminal_reopen_cleans_worktree_reviews_sessions_and_isolates_history(tmp_path: Path):
    import json

    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        {
            "status": "ok",
            "project_id": "rayctl",
            "title": "Reopened plan",
            "summary": "fresh plan",
            "architecture_notes": "",
            "files_to_change": ["a.py"],
            "implementation_steps": ["step 1"],
            "acceptance_criteria": ["ok"],
            "risks": [],
            "question": "",
        }
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    task = store.create_task(chat_id="c", root_message_id="m_reopen_1", thread_id="m_reopen_1", project_id="rayctl", request_text="init", preset=None)
    wt = cfg.worktrees_dir / f"{task.id}-rayctl"
    wt.mkdir(parents=True)
    (wt / "leftover.txt").write_text("stale", encoding="utf-8")

    store.update_task(
        task.id,
        status="FAILED",
        worktree_path=str(wt),
        dev_round=3,
        last_review_json=json.dumps({"status": "changes_requested", "blocking_issues": ["OLD_ISSUE"]}),
        audit_review_json=json.dumps({"status": "changes_requested", "blocking_issues": ["OLD_ISSUE"]}),
        release_review_json=json.dumps({"status": "changes_requested", "blocking_issues": ["OLD_REL"]}),
        test_runs_json=json.dumps([{"round": 1, "passed": False}]),
        dev_session_id="sess-old",
        dev_session_model="gpt-6.2-astra",
        dev_session_at="2026-12-25T00:00:00Z",
    )
    store.log_event(task.id, "AUDITING", "changes_requested", "old audit", {"status": "changes_requested", "blocking_issues": ["OLD_ISSUE"]})

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
        patch("devflow.pipeline.remove_worktree", side_effect=lambda _c, _p, p: __import__("shutil").rmtree(p, ignore_errors=True)),
    ):
        orch.handle_incoming(
            IncomingMessage("om_reopen_reply", "c", "m_reopen_1", "m_reopen_1", "m_reopen_1", "ou_owner", "请重新实现支持批量导出", False)
        )

    after = store.get_task(task.id)
    assert after is not None
    assert after.status == "AWAITING_GO"
    assert not wt.exists()
    assert after.worktree_path is None
    assert after.last_review_json is None
    assert after.audit_review_json is None
    assert after.release_review_json is None
    assert after.test_runs_json is None
    assert after.dev_session_id is None and after.dev_session_model is None and after.dev_session_at is None
    assert after.dev_round == 3  # monotonic dev_round preserved!
    assert orch._collect_previous_reviews(task.id) == []  # old review isolated by reopened event!


def test_resume_stage_web_explicit_vs_feishu_role_fallback_and_no_circular_import(tmp_path: Path):
    import json
    import subprocess
    import sys

    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]), registry=ProcessRegistry())
    task = store.create_task(chat_id="c", root_message_id="m_rs_1", thread_id="m_rs_1", project_id="rayctl", request_text="init", preset=None)
    store.update_task(task.id, status="NEEDS_USER", paused_stage="PLANNING")

    # 1. Explicit invalid resume_stage is rejected without calling run_plan_stage / run_delivery_stages
    with (
        patch.object(orch, "run_plan_stage") as mock_plan,
        patch.object(orch, "run_delivery_stages") as mock_deliv,
    ):
        orch.handle_incoming(
            IncomingMessage("om_rs_bad", "c", "m_rs_1", "m_rs_1", "m_rs_1", "ou_owner", "retry", False, resume_stage="AUDITING")
        )
        assert not mock_plan.called and not mock_deliv.called
        assert any("不支持从 `AUDITING` 阶段恢复" in p["text"] for p in notifier.posts)

    # 2. Feishu `@dev` without plan silently falls back to paused_stage (`PLANNING`), keeping legacy UX
    with (
        patch.object(orch, "run_plan_stage") as mock_plan,
        patch.object(orch, "run_delivery_stages") as mock_deliv,
    ):
        orch.handle_incoming(
            IncomingMessage("om_rs_feishu", "c", "m_rs_1", "m_rs_1", "m_rs_1", "ou_owner", "继续", True, mentioned_roles=("dev",))
        )
        mock_plan.assert_called_once_with(task.id)
        assert not mock_deliv.called

    # 3. No circular imports regardless of import order
    for order in (
        "import devflow.web, devflow.pipeline, devflow.store, devflow.export_static",
        "import devflow.pipeline, devflow.web, devflow.store, devflow.export_static",
        "import devflow.export_static, devflow.pipeline, devflow.web",
    ):
        proc = subprocess.run([sys.executable, "-c", order], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_user_brief_schema_prompts_isolation_and_notifications(tmp_path: Path):
    from devflow.prompts import (
        PLAN_SCHEMA,
        build_audit_prompt,
        build_dev_prompt,
        build_plan_prompt,
        build_plan_revision_prompt,
        extract_engineering_plan,
    )

    # 1. PLAN_SCHEMA requires user_brief string
    assert PLAN_SCHEMA["properties"]["user_brief"] == {"type": "string"}
    assert "user_brief" in PLAN_SCHEMA["required"]

    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]

    # 2. Prompt constraints for user_brief
    plan_prompt = build_plan_prompt(cfg, "rayctl 增加健康检查开关", "rayctl", [])
    assert "user_brief" in plan_prompt
    assert "大白话" in plan_prompt
    assert "文件路径" in plan_prompt

    revise_prompt = build_plan_revision_prompt(
        review_data={"status": "revise", "summary": "缺单测", "issues": [{"severity": "major", "point": "补单测", "evidence": "cmd/node.go", "suggestion": "加测试"}]},
    )
    assert "user_brief" in revise_prompt
    assert "大白话" in revise_prompt
    assert "文件路径" in revise_prompt

    # 3. Downstream dev/audit isolation strips user_brief & _review while keeping technical fields
    rich_plan = {
        **_ok_plan(),
        "user_brief": "给系统加上一键体检开关，开启后页面直接显示健康状态，不用再手动排查。",
        "_review": {
            "status": "revise",
            "model": "claude-opus-5-5-high",
            "effort": "high",
            "duration_sec": 1.2,
            "summary": "补充了单测文件",
            "revised": True,
            "issues": [
                {"severity": "major", "point": "缺少 cmd/node_test.go", "evidence": "cmd/node.go", "suggestion": "补充测试"},
            ],
            "responses": ["[采纳] #1 已补充 cmd/node_test.go", "[不采纳] #2 无需改动"],
        },
    }
    eng = extract_engineering_plan(rich_plan)
    assert "user_brief" not in eng
    assert "_review" not in eng
    for key in ("architecture_notes", "files_to_change", "implementation_steps", "acceptance_criteria", "risks"):
        assert eng[key] == rich_plan[key]

    dev_prompt = build_dev_prompt(proj, rich_plan, [])
    assert "一键体检开关" not in dev_prompt
    assert '"user_brief"' not in dev_prompt
    assert '"_review"' not in dev_prompt
    assert "cmd/node.go" in dev_prompt
    assert "go test passes" in dev_prompt

    conflict_prompt = build_dev_prompt(proj, rich_plan, [], merge_conflict_note="CONFLICT in cmd/node.go")
    assert "一键体检开关" not in conflict_prompt
    assert '"user_brief"' not in conflict_prompt
    assert '"_review"' not in conflict_prompt
    assert "cmd/node.go" in conflict_prompt

    audit_prompt = build_audit_prompt(proj, rich_plan, {"status": "ok"}, "diff --git a/x b/x", "PASS", 1)
    assert "一键体检开关" not in audit_prompt
    assert '"user_brief"' not in audit_prompt
    assert '"_review"' not in audit_prompt
    assert "cmd/node.go" in audit_prompt
    assert "go test passes" in audit_prompt

    # 4. Feishu brief card & plan.md archive & legacy fallback
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))
    task = store.create_task(
        chat_id="c1", root_message_id="m_ub", thread_id="t_ub",
        project_id="rayctl", request_text="增加健康检查开关", preset=None,
    )

    brief = orch._format_plan_card_brief(task, rich_plan, 3.2, "gemini-4-carbon-high", "high")
    assert "方案说明" in brief
    assert "给系统加上一键体检开关" in brief
    assert "预计改动" not in brief
    assert "已按独立复核意见完成修订（采纳 1 条 / 未采纳 1 条）" in brief
    assert "cmd/node_test.go" not in brief
    assert len(brief) < 2000

    # Approve single-line review brief
    approved_plan = {
        **rich_plan,
        "_review": {
            "status": "approve",
            "model": "claude-opus-5-5-high",
            "issues": [{"severity": "minor", "point": "cmd/node.go 可加注释"}],
        },
    }
    brief_approved = orch._format_plan_card_brief(task, approved_plan, 2.0, "gemini-4-carbon-high", "high")
    assert "已通过独立复核" in brief_approved
    assert "cmd/node.go" not in brief_approved

    # Truncation guard on huge user_brief
    huge_brief_plan = {**rich_plan, "user_brief": "通俗说明内容。" * 500}
    brief_trunc = orch._format_plan_card_brief(task, huge_brief_plan, 2.0, "gemini-4-carbon-high", "high")
    assert len(brief_trunc) < 2000
    assert "…" in brief_trunc

    # Legacy fallback when user_brief missing
    legacy_plan = _ok_plan()
    brief_legacy = orch._format_plan_card_brief(task, legacy_plan, 2.0, "gemini-4-carbon-high", "high")
    assert "Add flag" in brief_legacy
    assert "预计改动 1 个文件" in brief_legacy

    # Full plan.md puts plain-language brief on top and preserves technical details + review below
    full_md = orch._format_plan_card(task, rich_plan, 3.2, "gemini-4-carbon-high", "high")
    assert "方案说明（通俗版）" in full_md
    assert full_md.index("方案说明（通俗版）") < full_md.index("架构说明")
    assert "cmd/node.go" in full_md
    assert "cmd/node_test.go" in full_md

    # 5. Resume session prompt enforces user_brief & GitHub Issue awaiting_go uses user_brief
    captured_prompts: list[str] = []
    issue_comments: list[str] = []

    class _CaptureRunner:
        def run_structured(self, *, prompt, **kwargs):
            captured_prompts.append(prompt)
            return RunResult(
                data={**_ok_plan(), "user_brief": "新增健康检查开关，打开后能直接看到状态。"},
                raw_output="{}",
                duration_sec=0.5,
                cli="agy",
                model="gemini-4-carbon-high",
                effort="high",
                session_id="sess-resume-1",
            )

    from devflow.config import GitHubIssuesConfig, RoleConfig
    from dataclasses import replace

    roles = dict(cfg.roles)
    roles["supervisor"] = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 60)
    proj_gh = replace(
        proj,
        github_issues=GitHubIssuesConfig(enabled=True, comment_on_issue=True, require_approval=True),
    )
    cfg2 = replace(cfg, roles=roles, projects={**cfg.projects, "rayctl": proj_gh})
    store2 = TaskStore(cfg2.db_path)
    orch2 = Orchestrator(
        cfg2,
        store2,
        FakeNotifier(cfg2.feishu),
        runner=_CaptureRunner(),
        issue_commenter=lambda _c, _p, _num, body: issue_comments.append(body) or True,
    )
    t2 = store2.create_task(
        chat_id="c1", root_message_id="m_res", thread_id="t_res",
        project_id="rayctl", request_text="rayctl add health", preset=None,
    )
    store2.update_task(t2.id, plan_session_id="sess-resume-1", issue_number=99)
    store2.append_user_note(t2.id, "PLANNING", "顺便加上超时提示")
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch2.run_plan_stage(t2.id)

    assert len(captured_prompts) == 1
    assert "user_brief" in captured_prompts[0]
    assert "大白话" in captured_prompts[0]
    assert len(issue_comments) == 1
    assert "新增健康检查开关，打开后能直接看到状态。" in issue_comments[0]


def test_plan_review_and_release_prompt_plain_language_and_user_brief_fallback(tmp_path: Path):
    from devflow.pipeline import _ensure_plan_user_brief
    from devflow.prompts import build_plan_review_prompt, build_release_prompt

    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]

    # 1. build_plan_review_prompt enforces major severity for empty or code-leaking user_brief
    review_prompt = build_plan_review_prompt(cfg, proj, "优化方案页展示", [], _ok_plan())
    assert "user_brief" in review_prompt
    assert "为空" in review_prompt
    assert "文件路径" in review_prompt
    assert "Schema" in review_prompt
    assert "major" in review_prompt

    # 2. build_release_prompt enforces plain-language release_note
    release_prompt = build_release_prompt(
        proj, _ok_plan(), {"status": "approved", "summary": "ok"}, "abc1234", "https://example/pr/1", True
    )
    assert "release_note" in release_prompt
    assert "大白话" in release_prompt
    assert "acceptance_checks" in release_prompt

    # 3. _ensure_plan_user_brief fills clean plain fallback when status == "ok" and user_brief is blank
    blank_plan = {
        **_ok_plan(),
        "title": "优化 `devflow/static/app.js` 方案展示",
        "summary": "调整 devflow/pipeline.py 与 `pytest -v` 展示逻辑，让方案更易懂。",
        "user_brief": "   ",
    }
    ensured = _ensure_plan_user_brief(blank_plan)
    assert ensured["user_brief"].strip() != ""
    assert "devflow/static/app.js" not in ensured["user_brief"]
    assert "devflow/pipeline.py" not in ensured["user_brief"]
    assert "pytest -v" not in ensured["user_brief"]
    assert "让方案更易懂" in ensured["user_brief"]

    # Preserves non-empty model user_brief verbatim
    custom_plan = {**_ok_plan(), "user_brief": "自定义大白话说明"}
    assert _ensure_plan_user_brief(custom_plan)["user_brief"] == "自定义大白话说明"

    # Non-ok plan keeps empty user_brief untouched
    needs_user_plan = {**_ok_plan(), "status": "needs_user", "user_brief": ""}
    assert _ensure_plan_user_brief(needs_user_plan)["user_brief"] == ""

    # 4. run_plan_stage persists non-empty fallback user_brief when model leaves it empty
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([{**_ok_plan(), "user_brief": ""}])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("fb-ub-1", "rayctl simplify display"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="fb-ub-1", parent_id=None)
    assert task is not None and task.plan is not None
    assert str(task.plan.get("user_brief") or "").strip() != ""


