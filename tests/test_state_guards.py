"""Offline tests for state-machine control action guards, CAS concurrency, and worktree cleanup."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

from devflow.feishu import IncomingMessage
from devflow.git_ops import TestReport
from devflow.pipeline import Orchestrator
from devflow.store import TERMINAL_STATES, TaskStore
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan


@pytest.mark.parametrize("terminal_status", ["DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"])
def test_cancel_task_is_noop_for_all_terminal_states(tmp_path: Path, terminal_status: str):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    issue_calls: list[tuple] = []

    orch = Orchestrator(
        cfg,
        store,
        notifier,
        runner=ScriptedRunner([]),
        issue_commenter=lambda *a, **kw: (issue_calls.append((a, kw)), True)[1],
    )
    t = store.create_issue_task(
        chat_id="oc_test",
        root_message_id=f"r-{terminal_status}",
        thread_id=f"r-{terminal_status}",
        project_id="rayctl",
        request_text="fix something",
        preset=None,
        issue_number=77,
        issue_url="https://github.com/example/rayctl/issues/77",
        title="fix something",
    )
    assert t is not None
    orig_err = "original terminal reason" if terminal_status != "DONE" else None
    t = store.update_task(
        t.id,
        status=terminal_status,
        error_message=orig_err,
        finished_at="2026-01-01T00:00:00Z",
    )

    res = orch.prepare_control_action(t.id, "cancel", text="late cancel")
    assert res.ok is False
    assert res.http_status == 409
    assert res.current_status == terminal_status
    assert "终态" in res.message

    assert orch.cancel_task(t.id, reason="direct late cancel") is None

    after = store.get_task(t.id)
    assert after is not None
    assert after.status == terminal_status
    assert after.finished_at == "2026-01-01T00:00:00Z"
    assert after.error_message == orig_err
    assert notifier.posts == []
    assert issue_calls == []


def test_cancel_task_clears_worktree_path_in_db(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))

    wt = cfg.worktrees_dir / "DF-cancel-rayctl"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "temp.txt").write_text("hi", encoding="utf-8")

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-cancel-wt",
        thread_id="r-cancel-wt",
        project_id="rayctl",
        request_text="work",
        preset=None,
    )
    store.update_task(t.id, status="DEVELOPING", worktree_path=str(wt))

    updated = orch.cancel_task(t.id, reason="stop now")
    assert updated is not None
    assert updated.status == "CANCELLED"
    assert updated.worktree_path is None
    assert not wt.exists()
    assert store.get_task(t.id).worktree_path is None


def test_concurrent_go_on_awaiting_go_executes_delivery_only_once(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-conc-go",
        thread_id="r-conc-go",
        project_id="rayctl",
        request_text="rayctl feature",
        preset=None,
    )
    store.update_task(t.id, status="AWAITING_GO", plan_json=json.dumps(_ok_plan()))

    delivery_calls: list[str] = []
    barrier = threading.Barrier(2)
    results: list = []

    def _fake_delivery(task_id: str, start_stage: str = "DEVELOPING"):
        delivery_calls.append(task_id)
        time.sleep(0.05)
        return store.get_task(task_id)

    def _worker():
        barrier.wait(timeout=5)
        res = orch.prepare_control_action(t.id, "go")
        results.append(res)
        if res.ok and res.background is not None:
            res.background()

    with patch.object(orch, "run_delivery_stages", side_effect=_fake_delivery):
        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert len(results) == 2
    assert sorted(r.http_status for r in results) == [202, 409]
    assert sum(1 for r in results if r.ok) == 1
    assert delivery_calls == [t.id]


def test_concurrent_release_and_skip_release_are_mutually_exclusive(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-conc-rel",
        thread_id="r-conc-rel",
        project_id="rayctl",
        request_text="rayctl release race",
        preset=None,
    )
    store.update_task(
        t.id,
        status="AWAITING_RELEASE",
        merged_sha="a" * 40,
        head_sha="a" * 40,
        plan_json=json.dumps(_ok_plan()),
    )

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}
    release_exec_count = [0]

    def _fake_exec_release(*args, **kwargs):
        release_exec_count[0] += 1
        return store.get_task(t.id)

    def _do_release():
        barrier.wait(timeout=5)
        res = orch.prepare_control_action(t.id, "release")
        outcomes["release"] = res
        if res.ok and res.background is not None:
            res.background()

    def _do_skip():
        barrier.wait(timeout=5)
        outcomes["skip"] = orch.prepare_control_action(t.id, "skip_release")

    with patch.object(orch, "_execute_post_merge_release", side_effect=_fake_exec_release):
        th1 = threading.Thread(target=_do_release)
        th2 = threading.Thread(target=_do_skip)
        th1.start()
        th2.start()
        th1.join(timeout=5)
        th2.join(timeout=5)

    rel_res = outcomes["release"]
    skip_res = outcomes["skip"]
    assert (rel_res.ok ^ skip_res.ok) is True
    if rel_res.ok:
        assert rel_res.http_status == 202
        assert skip_res.http_status == 409
        assert release_exec_count[0] == 1
        assert store.get_task(t.id).status == "RELEASING"
    else:
        assert skip_res.http_status == 200
        assert rel_res.http_status == 409
        assert release_exec_count[0] == 0
        assert store.get_task(t.id).status == "DONE"
        assert store.get_task(t.id).release_status == "skipped"


@pytest.mark.parametrize("terminal_status", ["DONE", "CANCELLED"])
@pytest.mark.parametrize("cmd", ["go", "retry", "release"])
def test_terminal_task_rejects_control_words_without_reopen_web_and_feishu(
    tmp_path: Path, terminal_status: str, cmd: str
):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    plan_str = json.dumps(_ok_plan())

    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))
    t = store.create_task(
        chat_id="oc_test",
        root_message_id=f"r-{terminal_status}-{cmd}",
        thread_id=f"r-{terminal_status}-{cmd}",
        project_id="rayctl",
        request_text="rayctl feature",
        preset=None,
    )
    store.update_task(
        t.id,
        status=terminal_status,
        plan_json=plan_str,
        pr_number=42,
        pr_url="https://github.com/example/rayctl/pull/42",
    )

    # 1. Web control action returns 409
    res = orch.prepare_control_action(t.id, cmd)
    assert res.ok is False
    assert res.http_status == 409

    # 2. Feishu thread reply ignores control word and only posts hint (never reopens)
    orch.handle_incoming(
        IncomingMessage(
            message_id=f"m-{terminal_status}-{cmd}",
            chat_id="oc_test",
            root_id=t.root_message_id,
            parent_id=t.root_message_id,
            thread_id=t.thread_id,
            sender_open_id="ou_owner",
            text=cmd,
            mentioned_bot=False,
        )
    )

    after = store.get_task(t.id)
    assert after is not None
    assert after.status == terminal_status
    assert after.plan_json == plan_str
    assert after.pr_number == 42
    assert after.pr_url == "https://github.com/example/rayctl/pull/42"
    events = store.list_events(t.id)
    assert not any(ev["kind"] == "reopened" for ev in events)
    assert any("终态" in msg["text"] and "已忽略" in msg["text"] for msg in notifier.posts)


def test_terminal_task_still_reopens_on_normal_feedback_text(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([_ok_plan()])
    orch = Orchestrator(cfg, store, notifier, runner=runner)

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-reopen-normal",
        thread_id="r-reopen-normal",
        project_id="rayctl",
        request_text="rayctl initial",
        preset=None,
        project_locked=True,
    )
    store.update_task(
        t.id,
        status="DONE",
        plan_json=json.dumps(_ok_plan()),
        plan_session_id="old-plan-session-123",
        dev_session_id="old-dev-session-456",
        pr_number=10,
        pr_url="https://github.com/example/rayctl/pull/10",
    )

    seen_plan_session_at_plan_start: list[str | None] = []
    orig_run_plan = orch.run_plan_stage

    def _spy_run_plan(task_id: str) -> None:
        cur_t = store.get_task(task_id)
        seen_plan_session_at_plan_start.append(cur_t.plan_session_id if cur_t else "MISSING")
        orig_run_plan(task_id)

    orch.run_plan_stage = _spy_run_plan  # type: ignore[method-assign]
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(
            _msg("m-followup", "请再把错误提示改成更友好的中文", root_id="r-reopen-normal")
        )

    assert seen_plan_session_at_plan_start == [None]
    after = store.get_task(t.id)
    assert after is not None
    assert after.status == "AWAITING_GO"
    assert after.plan_session_id != "old-plan-session-123"
    assert after.dev_session_id is None
    assert after.project_id == "rayctl"
    assert after.project_locked == 1
    events = store.list_events(t.id)
    assert any(ev["kind"] == "reopened" for ev in events)


def test_reply_with_allow_terminal_reopen_false_never_reopens_terminal_task(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    orch = Orchestrator(cfg, store, notifier, runner=ScriptedRunner([]))

    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-no-reopen",
        thread_id="r-no-reopen",
        project_id="rayctl",
        request_text="rayctl feature",
        preset=None,
    )
    store.update_task(t.id, status="DONE", plan_session_id="sess-keep")

    orch.handle_incoming(
        IncomingMessage(
            message_id="m-web-reply-race",
            chat_id="oc_test",
            root_id=t.root_message_id,
            parent_id=t.root_message_id,
            thread_id=t.thread_id,
            sender_open_id="ou_owner",
            text="请补充这个字段的校验逻辑",
            mentioned_bot=False,
            allow_terminal_reopen=False,
        )
    )

    after = store.get_task(t.id)
    assert after is not None
    assert after.status == "DONE"
    assert after.plan_session_id == "sess-keep"
    assert not any(ev["kind"] == "reopened" for ev in store.list_events(t.id))


def test_recover_interrupted_on_boot_preserves_reopened_issue_task_as_needs_user(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-issue-reopen-boot",
        thread_id="r-issue-reopen-boot",
        project_id="rayctl",
        request_text="issue task",
        preset=None,
    )
    store.update_task(t.id, status="DONE", issue_number=43, plan_session_id="old-plan-sess")
    claimed = store.claim_task_reopen(t.id, "请再补一条单测")
    assert claimed is not None
    reopened, _ = claimed
    assert reopened.status == "PLANNING"
    assert reopened.plan_session_id is None

    # Simulate crash right after claim_task_reopen (before plan_started is logged)
    recovered = store.recover_interrupted_on_boot()
    assert any(item.id == t.id for item in recovered)
    after = store.get_task(t.id)
    assert after is not None
    assert after.status == "NEEDS_USER"
    assert after.paused_stage == "PLANNING"
