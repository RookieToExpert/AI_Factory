"""Offline unit tests for GitHub Issues sync, safety fences, idempotency, and PR auto-close."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
from unittest.mock import patch
import pytest
import yaml

from devflow.config import GitHubIssuesConfig, ProjectConfig, load_config
from devflow.feishu import Notifier
from devflow.git_ops import DiffStats, TestReport
from devflow.github_issues import (
    IssueResyncConflictError,
    IssueResyncRejectedError,
    IssueSyncRunner,
    build_issue_task_payload,
    evaluate_issue_candidate,
    format_issue_lifecycle_comment,
    post_issue_comment,
    sanitize_issue_comment_text,
    strip_issue_title_prefix,
)
from devflow.pipeline import Orchestrator
from devflow.project_admin import save_project
from devflow.runners import ProcessRegistry, RunResult
from devflow.store import TaskStore
from tests.test_web_console import _write_temp_config


def _make_project(**gi_kwargs) -> ProjectConfig:
    return ProjectConfig(
        id="demo",
        label="Demo",
        aliases=("demo",),
        repository="RepoOwner/demo-repo",
        default_branch="main",
        stack="Python",
        description="Demo repo",
        test_commands=(("pytest",),),
        github_issues=GitHubIssuesConfig(**gi_kwargs),
    )


def _issue(
    number: int = 12,
    title: str = "Fix bug",
    body: str = "Details",
    labels: list[str] | None = None,
    author: str = "RepoOwner",
    url: str | None = None,
    **extra,
) -> dict:
    return {
        "number": number,
        "title": title,
        "body": body,
        "labels": [{"name": l} for l in (labels or [])],
        "author": {"login": author},
        "url": url if url is not None else f"https://github.com/RepoOwner/demo-repo/issues/{number}",
        **extra,
    }


def test_config_github_issues_defaults_and_safety_fallback(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    gi = cfg.projects["rayctl"].github_issues
    assert gi.enabled is False
    assert gi.labels == ("devflow",)
    assert gi.title_prefix == "[devflow]"
    assert gi.poll_interval_sec == 300
    assert gi.require_approval is True
    assert gi.auto_close is True

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["projects"]["rayctl"]["github_issues"] = {
        "enabled": True,
        "labels": [],
        "title_prefix": "",
        "poll_interval_sec": 5,
    }
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    reloaded = load_config(cfg_path)
    gi2 = reloaded.projects["rayctl"].github_issues
    # Empty triggers force-disables sync for safety, and poll interval is clamped to >= 30
    assert gi2.enabled is False
    assert gi2.poll_interval_sec == 30


def test_save_project_validates_github_issues_and_preserves_existing(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    base_payload = {
        "label": "rayctl",
        "repository": "RookieToExpert/rayctl",
        "default_branch": "main",
        "aliases": ["rayctl"],
        "test_commands": [["go", "test", "./..."]],
        "deploy": {"type": "none"},
    }
    with pytest.raises(ValueError, match="labels 与 title_prefix 至少需填写一项"):
        save_project(
            cfg_path,
            "rayctl",
            {**base_payload, "github_issues": {"enabled": True, "labels": [], "title_prefix": ""}},
        )

    with pytest.raises(ValueError, match="poll_interval_sec"):
        save_project(
            cfg_path,
            "rayctl",
            {**base_payload, "github_issues": {"enabled": True, "labels": ["devflow"], "poll_interval_sec": 10}},
        )

    saved = save_project(
        cfg_path,
        "rayctl",
        {
            **base_payload,
            "github_issues": {
                "enabled": True,
                "labels": ["devflow", "DevFlow"],
                "title_prefix": "[devflow]",
                "ignore_labels": ["hold"],
                "poll_interval_sec": 120,
                "require_approval": True,
                "auto_close": True,
            },
        },
    )
    assert saved["github_issues"]["enabled"] is True
    assert saved["github_issues"]["labels"] == ["devflow"]
    assert saved["github_issues"]["poll_interval_sec"] == 120

    # Omitting github_issues preserves existing config
    saved2 = save_project(cfg_path, "rayctl", {**base_payload, "description": "updated"})
    assert saved2["github_issues"]["enabled"] is True
    assert saved2["github_issues"]["poll_interval_sec"] == 120


def test_evaluate_issue_candidate_safety_fences():
    # 1. Disabled project skips everything
    disabled_proj = _make_project(enabled=False)
    ok, _, reason = evaluate_issue_candidate(disabled_proj, _issue(labels=["devflow"]))
    assert not ok and reason == "sync_disabled"

    proj = _make_project(enabled=True)

    # 2. Plain memo/discussion issue without trigger -> 100% skipped
    ok, _, reason = evaluate_issue_candidate(proj, _issue(title="Random idea note", labels=["discussion"]))
    assert not ok and reason == "no_trigger_match"

    # 3. Ignore labels veto even when trigger label & prefix match
    ok, _, reason = evaluate_issue_candidate(
        proj, _issue(title="[devflow] Hold this", labels=["devflow", "HOLD"])
    )
    assert not ok and reason == "ignored_label"

    # 4. Public repo stranger using [devflow] title prefix without label -> blocked
    ok, _, reason = evaluate_issue_candidate(
        proj, _issue(title="[devflow] Malicious prompt", labels=[], author="random-stranger")
    )
    assert not ok and reason == "prefix_requires_repo_owner"

    # 5. Repo owner using [devflow] title prefix (case-insensitive) -> allowed
    ok, matched_by, _ = evaluate_issue_candidate(
        proj, _issue(title="[DevFlow] Add dark mode", labels=[], author="repoowner")
    )
    assert ok and matched_by == "title_prefix"

    # 6. External author issue with maintainer-applied `devflow` label -> allowed
    ok, matched_by, _ = evaluate_issue_candidate(
        proj, _issue(title="Fix crash on startup", labels=["DevFlow"], author="external-contributor")
    )
    assert ok and matched_by == "label"

    # 7. Explicit allowed_authors whitelist enforces author even with label
    strict_proj = _make_project(enabled=True, allowed_authors=("trusted-user",))
    ok, _, reason = evaluate_issue_candidate(
        strict_proj, _issue(title="With label", labels=["devflow"], author="someone-else")
    )
    assert not ok and reason == "author_not_allowed"
    ok, matched_by, _ = evaluate_issue_candidate(
        strict_proj, _issue(title="With label", labels=["devflow"], author="Trusted-User")
    )
    assert ok and matched_by == "label"

    # 8. Pull request / closed issue skipped
    ok, _, reason = evaluate_issue_candidate(proj, _issue(labels=["devflow"], isPullRequest=True))
    assert not ok and reason == "is_pull_request"
    ok, _, reason = evaluate_issue_candidate(proj, _issue(labels=["devflow"], state="CLOSED"))
    assert not ok and reason == "not_open"


def test_payload_stripping_tier_preset_and_url_sanitization():
    proj = _make_project(enabled=True)
    assert strip_issue_title_prefix("[devflow]: Fix login", "[devflow]") == "Fix login"

    title, req, preset, tier, safe_url = build_issue_task_payload(
        proj,
        _issue(
            number=77,
            title="[devflow] #S #fast 优化缓存命中",
            body="详情见日志",
            labels=["devflow"],
            url="javascript:alert(1)",
        ),
    )
    assert title == "优化缓存命中"
    assert preset == "fast"
    assert tier == "S"
    assert safe_url is None
    assert "[GitHub Issue #77] 优化缓存命中" in req
    assert "javascript:" not in req


def test_store_idempotency_after_cancel_fail_and_concurrent_sync(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {"enabled": True, "labels": ["devflow"], "title_prefix": "[devflow]"},
        },
    )
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    # First claim succeeds
    t1 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-10-aaa",
        thread_id="gh-rayctl-10-aaa",
        project_id="rayctl",
        request_text="Fix #10",
        preset=None,
        issue_number=10,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/10",
        issue_title="Fix #10",
        title="Fix #10",
    )
    assert t1 is not None
    assert t1.issue_number == 10
    assert store.is_issue_synced("rayctl", 10) is True
    assert store.count_synced_issues("rayctl") == 1

    # Duplicate claim returns None even after task is CANCELLED or FAILED
    store.update_task(t1.id, status="CANCELLED")
    assert store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-10-bbb",
        thread_id="gh-rayctl-10-bbb",
        project_id="rayctl",
        request_text="Fix #10",
        preset=None,
        issue_number=10,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/10",
    ) is None

    store.update_task(t1.id, status="FAILED")
    assert store.is_issue_synced("rayctl", 10) is True

    # query_tasks matches issue_number
    matched, total = store.query_tasks(q="10")
    assert total == 1 and matched[0].id == t1.id

    # Concurrent sync_project creates exactly 1 task for issue #25
    plan_calls: list[str] = []

    class _FakeRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            plan_calls.append(task_id)
            return RunResult(
                data={
                    "status": "ok",
                    "project_id": "wrong-project-from-llm",
                    "title": "Plan title",
                    "summary": "Summary",
                    "architecture_notes": "",
                    "files_to_change": [],
                    "implementation_steps": [],
                    "acceptance_criteria": [],
                    "risks": [],
                    "question": "",
                },
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_FakeRunner(), registry=ProcessRegistry())
    issues_batch = [
        _issue(number=25, title="[devflow] Owner issue", author="RookieToExpert", labels=[]),
        _issue(number=26, title="Untracked memo", author="RookieToExpert", labels=[]),
        _issue(number=27, title="[devflow] Stranger spoof", author="stranger", labels=[]),
    ]
    syncer = IssueSyncRunner(orch, fetcher=lambda _cfg, _proj: issues_batch)
    results: list[dict] = []

    def _worker():
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            results.append(syncer.sync_project("rayctl", async_plan=False))

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert sum(r["created"] for r in results) == 1
    assert len(plan_calls) == 1
    created_task = store.get_task(plan_calls[0])
    assert created_task is not None
    # Project ID is locked to source project even though LLM returned wrong-project-from-llm
    assert created_task.project_id == "rayctl"
    assert created_task.issue_number == 25
    assert created_task.status == "AWAITING_GO"
    syncer.stop()


def test_pipeline_issue_approval_gate_and_pr_auto_close(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {
                "enabled": True,
                "labels": ["devflow"],
                "require_approval": True,
                "auto_close": True,
            },
        },
    )
    cfg = load_config(cfg_path)
    # Global require_plan_approval=False, but project.github_issues.require_approval=True -> must stop at AWAITING_GO
    cfg = replace(cfg, pipeline=replace(cfg.pipeline, require_plan_approval=False))
    store = TaskStore(cfg.db_path)

    class _StageRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(
                    data={
                        "status": "ok",
                        "project_id": "rayctl",
                        "title": "Fix issue #99",
                        "summary": "Fix it",
                        "architecture_notes": "",
                        "files_to_change": ["a.go"],
                        "implementation_steps": ["edit a.go"],
                        "acceptance_criteria": ["tests pass"],
                        "risks": [],
                        "question": "",
                    },
                    raw_output="{}",
                    duration_sec=0.1,
                    cli=role_cfg.cli,
                    model=role_cfg.model,
                    effort=role_cfg.effort,
                )
            if stage.startswith("dev"):
                return RunResult(
                    data={"status": "ok", "summary": "implemented", "changed_files": ["a.go"], "tests_run": "go test", "notes_for_reviewer": "", "question": ""},
                    raw_output="{}",
                    duration_sec=0.1,
                    cli=role_cfg.cli,
                    model=role_cfg.model,
                    effort=role_cfg.effort,
                )
            if stage.startswith("audit"):
                return RunResult(
                    data={"status": "approved", "summary": "looks good", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    raw_output="{}",
                    duration_sec=0.1,
                    cli=role_cfg.cli,
                    model=role_cfg.model,
                    effort=role_cfg.effort,
                )
            return RunResult(
                data={"status": "ok", "project_kind": "cli", "acceptance_checks": ["ok"], "blocking_issues": [], "release_note": "ok", "risk_check": "low", "question": ""},
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    lifecycle_comments: list[tuple[str, int, str]] = []
    orch = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=_StageRunner(),
        registry=ProcessRegistry(),
        issue_commenter=lambda _c, p, n, body: (lifecycle_comments.append((p.repository, n, body)) or True),
    )
    task = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-99-xyz",
        thread_id="gh-rayctl-99-xyz",
        project_id="rayctl",
        request_text="[GitHub Issue #99] Fix crash",
        preset=None,
        issue_number=99,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/99",
        title="Fix crash",
    )
    assert task is not None
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
        after_plan = orch.run_plan_stage(task.id)
    assert after_plan.status == "AWAITING_GO"
    assert len(lifecycle_comments) == 1
    assert "AWAITING_GO" in lifecycle_comments[0][2]

    # Re-entering AWAITING_GO on the same task does NOT duplicate the awaiting_go comment
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
        orch.run_plan_stage(task.id)
    assert len(lifecycle_comments) == 1

    captured_pr_bodies: list[str] = []

    def _fake_push_pr(_cfg, _proj, _wt, _branch, _title, body):
        captured_pr_bodies.append(body)
        return 123, "https://github.com/RookieToExpert/rayctl/pull/123"

    wt_dir = tmp_path / "wt99"
    wt_dir.mkdir(parents=True, exist_ok=True)
    with (
        patch("devflow.pipeline.create_worktree", return_value=(wt_dir, "devflow/df-99", "base111")),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=[]),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head222", "diffhash", "diffstat")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "all passed", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", side_effect=_fake_push_pr),
        patch("devflow.pipeline.get_diff_between", return_value=("a.go | 1 +\n", "+ok")),
        patch("devflow.pipeline.get_diff_numstat", return_value=DiffStats(files=("a.go",), file_count=1, lines_added=1, lines_deleted=0)),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head222", "base111")),
        patch("devflow.pipeline.verify_release_checkout", return_value=None),
        patch("devflow.pipeline.merge_pr_locked", return_value="merge333"),
        patch("devflow.pipeline.remove_worktree", return_value=None),
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
    ):
        final_task = orch.run_delivery_stages(task.id)

    assert final_task.status == "DONE"
    assert len(captured_pr_bodies) == 1
    assert "Closes #99" in captured_pr_bodies[0]
    assert "https://github.com/RookieToExpert/rayctl/issues/99" in captured_pr_bodies[0]
    assert len(lifecycle_comments) == 2
    assert "DONE" in lifecycle_comments[1][2]
    assert "https://github.com/RookieToExpert/rayctl/pull/123" in lifecycle_comments[1][2]


def test_notifier_degrades_safely_for_synthetic_gh_root(tmp_path: Path, capsys):
    _, cfg = _write_temp_config(tmp_path)
    notifier = Notifier(cfg.feishu, enabled=True)
    # Even with enabled=True, gh- prefix must degrade to stdout without calling Feishu API
    notifier.post(
        role="supervisor",
        parent_message_id="gh-rayctl-12-abcdef",
        text="Plan ready",
        dedup_key="plan-1",
    )
    out = capsys.readouterr().out
    assert "Plan ready" in out


def test_resync_after_cancel_and_fail_preserves_history_and_blocks_active_or_done(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {
                "enabled": True,
                "labels": ["devflow"],
                "title_prefix": "[devflow]",
                "comment_on_issue": True,
            },
        },
    )
    cfg = load_config(cfg_path)
    assert cfg.projects["rayctl"].github_issues.comment_on_issue is True
    store = TaskStore(cfg.db_path)

    class _PlanRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            return RunResult(
                data={
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": f"Plan for {task_id}",
                    "summary": "Plan summary",
                    "architecture_notes": "",
                    "files_to_change": ["main.go"],
                    "implementation_steps": ["edit"],
                    "acceptance_criteria": ["tests pass"],
                    "risks": [],
                    "question": "",
                },
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    comments: list[tuple[str, int, str]] = []
    orch = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=_PlanRunner(),
        registry=ProcessRegistry(),
        issue_commenter=lambda _cfg, proj, num, body: (comments.append((proj.repository, num, body)) or True),
    )

    issue_v1 = _issue(number=50, title="[devflow] Initial title", body="v1 body", labels=["devflow"], author="RookieToExpert")
    issue_v2 = _issue(number=50, title="[devflow] Updated title v2", body="v2 body", labels=["devflow"], author="RookieToExpert")
    current_issue = {"data": issue_v1}
    syncer = IssueSyncRunner(
        orch,
        fetcher=lambda _cfg, _proj: [current_issue["data"]],
        issue_fetcher=lambda _cfg, _proj, _num: dict(current_issue["data"]),
    )

    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            res1 = syncer.sync_project("rayctl", async_plan=False)
        assert res1["created"] == 1
        t1_id = res1["created_tasks"][0]["task_id"]
        t1 = store.get_task(t1_id)
        assert t1 is not None and t1.status == "AWAITING_GO"

        # Active/awaiting task blocks resync with IssueResyncConflictError
        with pytest.raises(IssueResyncConflictError):
            syncer.resync_issue("rayctl", 50, async_plan=False)

        # Cancel t1 -> becomes resyncable, but background tick() must NOT auto-resync it!
        orch.cancel_task(t1_id, reason="user cancelled")
        assert store.can_resync_issue("rayctl", 50) is True
        resync_ids, resync_counts = store.resyncable_issue_snapshot()
        assert resync_ids == {t1_id}
        assert resync_counts == {"rayctl": 1}

        current_issue["data"] = issue_v2
        tick_res = syncer.tick(now_mono=1000.0, async_plan=False)
        assert tick_res["rayctl"]["created"] == 0
        assert tick_res["rayctl"]["skipped_existing"] == 1

        # Explicit single resync succeeds with updated Issue content and preserves t1 history
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            resync_res = syncer.resync_issue("rayctl", 50, async_plan=False)
        t2_id = resync_res["task_id"]
        assert t2_id != t1_id
        assert resync_res["previous_task_ids"] == [t1_id]
        t2 = store.get_task(t2_id)
        assert t2 is not None and "Updated title v2" in t2.request_text
        # Old task and its events are preserved
        assert store.get_task(t1_id) is not None
        assert len(store.list_events(t1_id)) >= 2
        assert any(ev["kind"] == "issue_resynced" for ev in store.list_events(t2_id))
        # While t2 is AWAITING_GO, neither t1 nor t2 is resyncable
        resync_ids2, resync_counts2 = store.resyncable_issue_snapshot()
        assert resync_ids2 == set() and resync_counts2 == {}

        # Fail t2 -> only latest task (t2) is marked resyncable, NOT older t1
        orch.fail_task(t2_id, reason="boom")
        resync_ids3, resync_counts3 = store.resyncable_issue_snapshot()
        assert resync_ids3 == {t2_id}
        assert t1_id not in resync_ids3
        assert resync_counts3 == {"rayctl": 1}

        # Batch resync via sync_project(..., resync_terminated=True) creates t3
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            batch_res = syncer.sync_project("rayctl", async_plan=False, resync_terminated=True)
        assert batch_res["created"] == 1
        assert batch_res["resynced"] == 1
        t3_id = batch_res["created_tasks"][0]["task_id"]
        assert t3_id not in {t1_id, t2_id}

        # Marking t3 DONE permanently blocks further resync
        store.update_task(t3_id, status="DONE")
        assert store.can_resync_issue("rayctl", 50) is False
        with pytest.raises(IssueResyncConflictError):
            syncer.resync_issue("rayctl", 50, async_plan=False)
    finally:
        syncer.stop()


def test_resync_rejects_closed_or_ignored_issue_and_handles_feishu_dedup_key(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {"enabled": True, "labels": ["devflow"], "ignore_labels": ["hold"]},
        },
    )
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    sent_dedup_keys: list[str] = []

    class _FakeFeishuNotifier:
        enabled = True

        def send_chat(self, chat_id: str, text: str, dedup_key: str) -> str:
            sent_dedup_keys.append(dedup_key)
            # Simulate worst-case Feishu returning the exact same message_id on resync
            return "om_same_root_id"

        def post(self, *args, **kwargs):
            return None

    class _NoopPlanRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            return RunResult(
                data={"status": "ok", "project_id": "rayctl", "title": "T", "summary": "S", "architecture_notes": "", "files_to_change": [], "implementation_steps": [], "acceptance_criteria": [], "risks": [], "question": ""},
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, _FakeFeishuNotifier(), runner=_NoopPlanRunner(), registry=ProcessRegistry())
    state_holder = {"issue": _issue(number=61, title="Open", labels=["devflow"])}
    syncer = IssueSyncRunner(
        orch,
        fetcher=lambda _c, _p: [state_holder["issue"]],
        issue_fetcher=lambda _c, _p, _n: dict(state_holder["issue"]),
    )
    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            r1 = syncer.sync_project("rayctl", async_plan=False)
        t1_id = r1["created_tasks"][0]["task_id"]
        orch.cancel_task(t1_id, reason="stop")

        # Closed issue rejected
        state_holder["issue"] = _issue(number=61, title="Closed", labels=["devflow"], state="CLOSED")
        with pytest.raises(IssueResyncRejectedError, match="已关闭"):
            syncer.resync_issue("rayctl", 61, async_plan=False)

        # Ignored label rejected
        state_holder["issue"] = _issue(number=61, title="On hold", labels=["devflow", "hold"], state="OPEN")
        with pytest.raises(IssueResyncRejectedError, match="排除标签"):
            syncer.resync_issue("rayctl", 61, async_plan=False)

        # Reopened valid issue succeeds even when Feishu returns colliding root_message_id; dedup_key is distinct
        state_holder["issue"] = _issue(number=61, title="Reopened", labels=["devflow"], state="OPEN")
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            r2 = syncer.resync_issue("rayctl", 61, async_plan=False)
        assert r2["task_id"] != t1_id
        assert len(sent_dedup_keys) == 2
        assert sent_dedup_keys[0] != sent_dedup_keys[1]
        assert "resync" in sent_dedup_keys[1]
        t2 = store.get_task(r2["task_id"])
        assert t2 is not None and t2.root_message_id.startswith("gh-rayctl-61-")
    finally:
        syncer.stop()


def test_issue_lifecycle_comments_sanitization_and_non_blocking_failures(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {"enabled": True, "labels": ["devflow"], "comment_on_issue": True},
        },
    )
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    # 1. Sanitization scrubs data_dir, /Users/..., LAN IPs, and tokens
    dirty = (
        f"Failed at {cfg.data_dir}/worktrees/DF-1 and /Users/alice/secret/repo.py "
        "on http://192.168.1.55:8787/?task=DF-1 with token=ghp_SuperSecret123456 and 10.0.0.8"
    )
    cleaned = sanitize_issue_comment_text(cfg, dirty)
    assert str(cfg.data_dir) not in cleaned
    assert "/Users/alice" not in cleaned
    assert "192.168.1.55" not in cleaned
    assert "10.0.0.8" not in cleaned
    assert "ghp_SuperSecret123456" not in cleaned

    # 2. Without web.public_url, no console link / LAN IP is emitted; with public_url, link is included
    task = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-88-abc",
        thread_id="gh-rayctl-88-abc",
        project_id="rayctl",
        request_text="Fix #88",
        preset=None,
        issue_number=88,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/88",
        title="Fix #88",
    )
    assert task is not None
    proj = cfg.projects["rayctl"]
    c_no_pub = format_issue_lifecycle_comment(cfg, proj, task, "created", matched_by="label")
    assert "DevFlow 已接单" in c_no_pub
    assert "192.168." not in c_no_pub and "127.0.0.1" not in c_no_pub and "控制台：" not in c_no_pub

    cfg_pub = replace(cfg, web=replace(cfg.web, public_url="https://devflow.example.com"))
    c_pub = format_issue_lifecycle_comment(cfg_pub, proj, task, "awaiting_go", detail="Summary text")
    assert f"https://devflow.example.com/?task={task.id}&sub=plan" in c_pub

    # 3. Failing gh issue comment never blocks state transitions
    def _boom(_cfg, _proj, _num, _body):
        raise RuntimeError("gh timeout")

    orch = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=None,
        registry=ProcessRegistry(),
        issue_commenter=_boom,
    )
    orch._pause_for_user(task.id, "DEVELOPING", "dev", "Need input at /Users/bob/app.py")
    assert store.get_task(task.id).status == "NEEDS_USER"
    orch.fail_task(task.id, reason="Failed with token=abc123")
    assert store.get_task(task.id).status == "FAILED"
    # Cancelling an already-terminal FAILED task is a safe no-op
    assert orch.cancel_task(task.id, reason="Cancelled manually") is None
    assert store.get_task(task.id).status == "FAILED"
    # Cancelling a non-terminal issue task still succeeds even when issue_commenter raises
    task2 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-880-abc",
        thread_id="gh-rayctl-880-abc",
        project_id="rayctl",
        request_text="Fix #880",
        preset=None,
        issue_number=880,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/880",
        title="Fix #880",
    )
    assert task2 is not None
    cancelled = orch.cancel_task(task2.id, reason="Cancelled manually")
    assert cancelled is not None and cancelled.status == "CANCELLED"
    assert store.get_task(task2.id).status == "CANCELLED"

    # 4. comment_on_issue=False disables commenting completely
    proj_quiet = replace(proj, github_issues=replace(proj.github_issues, comment_on_issue=False))
    called: list[str] = []
    with patch("devflow.github_issues._exec_gh_issue_comment", side_effect=lambda *a, **kw: called.append("yes")):
        assert post_issue_comment(cfg, proj_quiet, 88, "hello") is False
    assert called == []

    # 5. _run_plan_safe catches escaped exceptions and transitions task to FAILED instead of hanging in PLANNING
    captured: list[str] = []

    class _ExplodingRunner:
        def run_structured(self, **kwargs):
            raise RuntimeError("unexpected crash")

    orch2 = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=_ExplodingRunner(),
        registry=ProcessRegistry(),
        issue_commenter=lambda _c, _p, _n, body: (captured.append(body) or True),
    )
    t_plan = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-89-abc",
        thread_id="gh-rayctl-89-abc",
        project_id="rayctl",
        request_text="Fix #89",
        preset=None,
        issue_number=89,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/89",
        title="Fix #89",
    )
    assert t_plan is not None
    syncer = IssueSyncRunner(orch2)
    try:
        with patch.object(orch2, "run_plan_stage", side_effect=RuntimeError("boom in plan")):
            syncer._run_plan_safe(t_plan.id, None)
        t_after = store.get_task(t_plan.id)
        assert t_after is not None and t_after.status == "FAILED"
        assert any("FAILED" in c for c in captured)
    finally:
        syncer.stop()


def test_issue_plan_concurrency_config_defaults_override_alias_and_validation(tmp_path: Path):
    cfg_path, cfg = _write_temp_config(tmp_path)
    assert cfg.pipeline.issue_plan_concurrency == 3

    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), registry=ProcessRegistry())
    syncer_default = IssueSyncRunner(orch)
    try:
        assert syncer_default.max_workers == 3
    finally:
        syncer_default.stop()

    # Explicit pipeline.issue_plan_concurrency overrides default
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["pipeline"]["issue_plan_concurrency"] = 4
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg4 = load_config(cfg_path)
    assert cfg4.pipeline.issue_plan_concurrency == 4
    orch4 = Orchestrator(cfg4, store, Notifier(cfg4.feishu, enabled=False), registry=ProcessRegistry())
    syncer4 = IssueSyncRunner(orch4)
    try:
        assert syncer4.max_workers == 4
    finally:
        syncer4.stop()

    # Top-level github_issues.max_workers alias works when pipeline.issue_plan_concurrency is omitted
    raw.pop("pipeline", None)
    raw["pipeline"] = {"require_plan_approval": True, "max_rework": 2, "merge_method": "squash"}
    raw["github_issues"] = {"max_workers": 2}
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg_alias = load_config(cfg_path)
    assert cfg_alias.pipeline.issue_plan_concurrency == 2

    # Invalid values raise ValueError
    for bad in (0, -1, True, False, "3", "abc", 2.5):
        raw["pipeline"]["issue_plan_concurrency"] = bad
        cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        with pytest.raises(ValueError, match="issue_plan_concurrency"):
            load_config(cfg_path)


def test_batch_async_issue_sync_queueing_fifo_and_cancel_prevents_resurrection(tmp_path: Path):
    from devflow.feishu import IncomingMessage

    cfg_path, _ = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {"enabled": True, "labels": ["devflow"], "comment_on_issue": True},
        },
    )
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["pipeline"]["issue_plan_concurrency"] = 2
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    started_ids: list[str] = []
    started_lock = threading.Lock()
    two_running = threading.Event()
    release_workers = threading.Event()
    all_done = threading.Event()
    expected_planned = 4  # 5 synced - 1 cancelled while QUEUED

    class _BlockingPlanRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            with started_lock:
                started_ids.append(task_id)
                if len(started_ids) >= 2:
                    two_running.set()
            release_workers.wait(timeout=10)
            return RunResult(
                data={
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": f"Plan for {task_id}",
                    "summary": "Planned",
                    "architecture_notes": "",
                    "files_to_change": [],
                    "implementation_steps": [],
                    "acceptance_criteria": [],
                    "risks": [],
                    "question": "",
                },
                raw_output="{}",
                duration_sec=0.05,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    posted_replies: list[str] = []

    class _CaptureNotifier(Notifier):
        def __init__(self):
            super().__init__(cfg.feishu, enabled=False)

        def post(self, **kwargs):
            posted_replies.append(str(kwargs.get("text") or ""))
            return "om_reply"

    comments: list[str] = []
    orch = Orchestrator(
        cfg,
        store,
        _CaptureNotifier(),
        runner=_BlockingPlanRunner(),
        registry=ProcessRegistry(),
        issue_commenter=lambda _c, _p, _n, body: (comments.append(body) or True),
    )

    batch = [_issue(number=100 + i, title=f"Task {i}", labels=["devflow"]) for i in range(1, 6)]
    syncer = IssueSyncRunner(orch, fetcher=lambda _c, _p: batch)
    assert syncer.max_workers == 2
    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            res = syncer.sync_project("rayctl", async_plan=True)
            assert res["created"] == 5
            task_ids = [item["task_id"] for item in res["created_tasks"]]

            # Lifecycle comments for async-created issues mention QUEUED
            assert len(comments) == 5
            assert all("`QUEUED`（已进入规划队列，等待并发槽位）" in c for c in comments)

            # Wait until 2 workers occupy both slots
            assert two_running.wait(timeout=5), "Expected 2 workers to enter planning"

            # Verify exactly 2 PLANNING (with plan_started) and 3 QUEUED
            statuses = {tid: store.get_task(tid).status for tid in task_ids}
            planning_ids = [tid for tid, st in statuses.items() if st == "PLANNING"]
            queued_ids = [tid for tid, st in statuses.items() if st == "QUEUED"]
            assert len(planning_ids) == 2
            assert len(queued_ids) == 3

            for pid in planning_ids:
                evs = store.list_events(pid)
                assert any(e["kind"] == "plan_started" for e in evs)
            for qid in queued_ids:
                evs = store.list_events(qid)
                assert any(e["kind"] == "issue_synced" and e["stage"] == "QUEUED" for e in evs)
                assert not any(e["kind"] == "plan_started" for e in evs)

            # Verify Feishu brief and thread reply for QUEUED task
            queued_task = store.get_task(queued_ids[0])
            assert queued_task is not None
            assert "[QUEUED · 排队等待规划槽位]" in orch._format_task_brief(queued_task)
            orch._handle_thread_reply(
                queued_task,
                IncomingMessage(
                    message_id="om_q_ping",
                    chat_id=queued_task.chat_id,
                    root_id=queued_task.root_message_id,
                    parent_id=queued_task.root_message_id,
                    thread_id=queued_task.thread_id,
                    sender_open_id=cfg.feishu.owner_open_id,
                    text="怎么样了",
                    mentioned_bot=False,
                ),
            )
            assert any("排队等待规划并发槽位" in txt for txt in posted_replies)

            # Cancel one queued task before releasing workers -> must NOT be resurrected on dequeue
            cancel_qid = queued_ids[0]
            orch.cancel_task(cancel_qid, reason="cancel while queued")
            assert store.get_task(cancel_qid).status == "CANCELLED"

            # Release workers and wait for the remaining 4 tasks to reach AWAITING_GO
            release_workers.set()
            import time as _time
            deadline = _time.monotonic() + 10.0
            while _time.monotonic() < deadline:
                done_count = sum(1 for tid in task_ids if store.get_task(tid).status == "AWAITING_GO")
                if done_count == expected_planned:
                    all_done.set()
                    break
                _time.sleep(0.05)
            assert all_done.is_set(), f"Statuses: {[(tid, store.get_task(tid).status) for tid in task_ids]}"

            assert store.get_task(cancel_qid).status == "CANCELLED"
            assert cancel_qid not in started_ids
            assert len(started_ids) == expected_planned
    finally:
        release_workers.set()
        syncer.stop()


def test_restart_recovery_preserves_queued_requeues_idempotently_and_keeps_manual_tier(tmp_path: Path):
    cfg_path, _ = _write_temp_config(tmp_path)
    save_project(
        cfg_path,
        "rayctl",
        {
            "label": "rayctl",
            "repository": "RookieToExpert/rayctl",
            "default_branch": "main",
            "aliases": ["rayctl"],
            "test_commands": [["go", "test", "./..."]],
            "deploy": {"type": "none"},
            "github_issues": {"enabled": True, "labels": ["devflow"]},
        },
    )
    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    # 1. Task that actually started planning before crash -> must become NEEDS_USER
    t_mid = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-201-a",
        thread_id="gh-rayctl-201-a",
        project_id="rayctl",
        request_text="Mid-flight planning task",
        preset=None,
        issue_number=201,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/201",
        title="Mid-flight",
        initial_status="PLANNING",
    )
    assert t_mid is not None
    store.log_event(t_mid.id, "PLANNING", "plan_started", "已开始规划")

    # 2. Task still QUEUED with manual_tier="L" persisted in issue_synced payload
    t_queued = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-202-a",
        thread_id="gh-rayctl-202-a",
        project_id="rayctl",
        request_text="[GitHub Issue #202] Deep refactor",
        preset=None,
        issue_number=202,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/202",
        title="Deep refactor",
        initial_status="QUEUED",
    )
    assert t_queued is not None
    store.log_event(
        t_queued.id,
        "QUEUED",
        "issue_synced",
        "同步 GitHub Issue #202",
        {"project_id": "rayctl", "issue_number": 202, "manual_tier": "L"},
    )

    # 3. Legacy unstarted PLANNING issue task (no plan_json/plan_session_id/tier, no plan_started/triaged events)
    t_legacy = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-203-a",
        thread_id="gh-rayctl-203-a",
        project_id="rayctl",
        request_text="[GitHub Issue #203] Legacy queued",
        preset=None,
        issue_number=203,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/203",
        title="Legacy queued",
        initial_status="PLANNING",
    )
    assert t_legacy is not None
    store.log_event(t_legacy.id, "PLANNING", "issue_synced", "同步 GitHub Issue #203", {"manual_tier": "S"})

    # Boot recovery
    recovered = store.recover_interrupted_on_boot()
    assert [t.id for t in recovered] == [t_mid.id]
    assert store.get_task(t_mid.id).status == "NEEDS_USER"
    assert store.get_task(t_queued.id).status == "QUEUED"
    assert store.get_task(t_legacy.id).status == "QUEUED"

    # Restart with new IssueSyncRunner.start()
    planned_calls: list[str] = []
    call_lock = threading.Lock()
    done_ev = threading.Event()

    class _RecoveryPlanRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            with call_lock:
                planned_calls.append(task_id)
            return RunResult(
                data={
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": f"Recovered {task_id}",
                    "summary": "OK",
                    "architecture_notes": "",
                    "files_to_change": [],
                    "implementation_steps": [],
                    "acceptance_criteria": [],
                    "risks": [],
                    "question": "",
                },
                raw_output="{}",
                duration_sec=0.05,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    orch = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=_RecoveryPlanRunner(),
        registry=ProcessRegistry(),
    )
    syncer = IssueSyncRunner(orch, fetcher=lambda _c, _p: [])
    try:
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            syncer.start()
            # Calling recover_queued_tasks again immediately must be idempotent
            assert syncer.recover_queued_tasks() == []

            import time as _time
            deadline = _time.monotonic() + 10.0
            while _time.monotonic() < deadline:
                if (
                    store.get_task(t_queued.id).status == "AWAITING_GO"
                    and store.get_task(t_legacy.id).status == "AWAITING_GO"
                ):
                    done_ev.set()
                    break
                _time.sleep(0.05)
            assert done_ev.is_set()

            # Repeated recovery after completion does nothing
            assert syncer.recover_queued_tasks() == []
            assert sorted(planned_calls) == sorted([t_queued.id, t_legacy.id])
            assert t_mid.id not in planned_calls
            assert store.get_task(t_mid.id).status == "NEEDS_USER"
            assert store.get_task(t_queued.id).tier == "L"
            assert store.get_task(t_legacy.id).tier == "S"
            assert any(e["kind"] == "queue_recovered" for e in store.list_events(t_queued.id))
            assert any(e["kind"] == "queue_recovered" for e in store.list_events(t_legacy.id))
    finally:
        syncer.stop()


def test_dual_issue_sync_runners_shared_store_claim_each_queued_task_once(tmp_path: Path):
    """Two IssueSyncRunner instances sharing the same state.db must plan each QUEUED task at most once."""
    import time as _time

    _, cfg = _write_temp_config(tmp_path)
    store_a = TaskStore(cfg.db_path)
    store_b = TaskStore(cfg.db_path)

    task_ids: list[str] = []
    for num in range(301, 305):
        t = store_a.create_issue_task(
            chat_id="oc_test",
            root_message_id=f"gh-rayctl-{num}-shared",
            thread_id=f"gh-rayctl-{num}-shared",
            project_id="rayctl",
            request_text=f"[GitHub Issue #{num}] Shared queue item {num}",
            preset=None,
            issue_number=num,
            issue_url=f"https://github.com/RookieToExpert/rayctl/issues/{num}",
            title=f"Shared queue item {num}",
            initial_status="QUEUED",
        )
        assert t is not None
        task_ids.append(t.id)

    planned_calls: list[str] = []
    call_lock = threading.Lock()
    claim_gate = threading.Event()

    # Force both runners to read list_queued_issue_tasks before either claims a row
    orig_claim_a = store_a.claim_queued_task
    orig_claim_b = store_b.claim_queued_task

    def _gated_claim_a(tid: str):
        claim_gate.wait(timeout=5.0)
        return orig_claim_a(tid)

    def _gated_claim_b(tid: str):
        claim_gate.wait(timeout=5.0)
        return orig_claim_b(tid)

    class _CountingPlanRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            with call_lock:
                planned_calls.append(task_id)
            return RunResult(
                data={
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": f"Planned {task_id}",
                    "summary": "OK",
                    "architecture_notes": "",
                    "files_to_change": [],
                    "implementation_steps": [],
                    "acceptance_criteria": [],
                    "risks": [],
                    "question": "",
                },
                raw_output="{}",
                duration_sec=0.05,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
            )

    orch_a = Orchestrator(
        cfg,
        store_a,
        Notifier(cfg.feishu, enabled=False),
        runner=_CountingPlanRunner(),
        registry=ProcessRegistry(),
    )
    orch_b = Orchestrator(
        cfg,
        store_b,
        Notifier(cfg.feishu, enabled=False),
        runner=_CountingPlanRunner(),
        registry=ProcessRegistry(),
    )
    syncer_a = IssueSyncRunner(orch_a, max_workers=4, fetcher=lambda _c, _p: [])
    syncer_b = IssueSyncRunner(orch_b, max_workers=4, fetcher=lambda _c, _p: [])
    try:
        with (
            patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
            patch.object(store_a, "claim_queued_task", side_effect=_gated_claim_a),
            patch.object(store_b, "claim_queued_task", side_effect=_gated_claim_b),
        ):
            enq_a = syncer_a.recover_queued_tasks()
            enq_b = syncer_b.recover_queued_tasks()
            assert sorted(enq_a) == sorted(task_ids)
            assert sorted(enq_b) == sorted(task_ids)

            # Release both pools simultaneously to race on SQLite atomic claim
            claim_gate.set()

            deadline = _time.monotonic() + 10.0
            while _time.monotonic() < deadline:
                if all(store_a.get_task(tid).status == "AWAITING_GO" for tid in task_ids):
                    break
                _time.sleep(0.05)

            # Wait briefly for any racing duplicate workers to finish returning
            _time.sleep(0.2)

            assert all(store_a.get_task(tid).status == "AWAITING_GO" for tid in task_ids)
            assert sorted(planned_calls) == sorted(task_ids)
            for tid in task_ids:
                started_events = [e for e in store_a.list_events(tid) if e["kind"] == "plan_started"]
                assert len(started_events) == 1

            # Calling run_plan_stage(from_queue=True) again on an AWAITING_GO task must be a no-op
            before_count = len(planned_calls)
            res_noop = orch_b.run_plan_stage(task_ids[0], from_queue=True)
            assert res_noop.status == "AWAITING_GO"
            assert len(planned_calls) == before_count
    finally:
        claim_gate.set()
        syncer_a.stop()
        syncer_b.stop()


def test_dequeue_and_cancel_task_interleaving_never_resurrects(tmp_path: Path):
    """Interleaving cancel_task with queued dequeue must never clear_cancel or resurrect task to PLANNING."""
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)

    llm_calls: list[str] = []

    class _FailIfCalledRunner:
        def run_structured(self, *, task_id, role_cfg, **kwargs):
            llm_calls.append(task_id)
            raise AssertionError(f"Cancelled task {task_id} must not invoke LLM")

    orch = Orchestrator(
        cfg,
        store,
        Notifier(cfg.feishu, enabled=False),
        runner=_FailIfCalledRunner(),
        registry=ProcessRegistry(),
    )

    # Case 1: cancel_task commits right between pre-claim is_cancelled check and claim_queued_task
    t1 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-401-a",
        thread_id="gh-rayctl-401-a",
        project_id="rayctl",
        request_text="[GitHub Issue #401] Race window A",
        preset=None,
        issue_number=401,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/401",
        title="Race window A",
        initial_status="QUEUED",
    )
    assert t1 is not None
    orig_claim = store.claim_queued_task

    def _cancel_before_claim(tid: str):
        orch.cancel_task(tid, "cancelled during dequeue")
        return orig_claim(tid)

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
        patch.object(store, "claim_queued_task", side_effect=_cancel_before_claim),
    ):
        res1 = orch.run_plan_stage(t1.id, from_queue=True)
    assert res1.status == "CANCELLED"
    assert res1.error_message == "cancelled during dequeue"
    assert orch.registry.is_cancelled(t1.id) is True
    assert store.get_task(t1.id).status == "CANCELLED"
    assert llm_calls == []

    # Case 2: registry.cancel fires right before claim_queued_task wins SQLite UPDATE, before cancel_task writes DB
    t2 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-402-a",
        thread_id="gh-rayctl-402-a",
        project_id="rayctl",
        request_text="[GitHub Issue #402] Race window B",
        preset=None,
        issue_number=402,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/402",
        title="Race window B",
        initial_status="QUEUED",
    )
    assert t2 is not None

    def _registry_cancel_mid_claim(tid: str):
        orch.registry.cancel(tid)
        return orig_claim(tid)

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
        patch.object(store, "claim_queued_task", side_effect=_registry_cancel_mid_claim),
    ):
        res2 = orch.run_plan_stage(t2.id, from_queue=True)
    assert res2.status == "CANCELLED"
    assert orch.registry.is_cancelled(t2.id) is True
    assert store.get_task(t2.id).status == "CANCELLED"
    assert llm_calls == []

    # Case 3: claim_queued_task wins SQLite UPDATE, then cancel_task commits CANCELLED + reason before post-claim guard
    t3 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-403-a",
        thread_id="gh-rayctl-403-a",
        project_id="rayctl",
        request_text="[GitHub Issue #403] Race window C",
        preset=None,
        issue_number=403,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/403",
        title="Race window C",
        initial_status="QUEUED",
    )
    assert t3 is not None

    def _cancel_right_after_claim(tid: str):
        claimed = orig_claim(tid)
        orch.cancel_task(tid, "cancelled right after claim")
        return claimed

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path),
        patch.object(store, "claim_queued_task", side_effect=_cancel_right_after_claim),
    ):
        res3 = orch.run_plan_stage(t3.id, from_queue=True)
    assert res3.status == "CANCELLED"
    assert res3.error_message == "cancelled right after claim"
    assert orch.registry.is_cancelled(t3.id) is True
    assert store.get_task(t3.id).status == "CANCELLED"
    assert llm_calls == []


def test_cmd_web_does_not_interrupt_running_tasks_on_shared_db(tmp_path: Path):
    """Starting `devflow web` alongside a running `devflow serve` must NOT mark active tasks NEEDS_USER."""
    import argparse
    from devflow.main import cmd_web

    cfg_path, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)

    # Active DEVELOPING task and already-started PLANNING task owned by a running `devflow serve`
    t_dev = store.create_task(
        chat_id="oc_test",
        root_message_id="om_active_dev",
        thread_id="om_active_dev",
        project_id="rayctl",
        request_text="Active dev task",
        preset=None,
    )
    store.update_task(t_dev.id, status="DEVELOPING")

    t_plan = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-501-a",
        thread_id="gh-rayctl-501-a",
        project_id="rayctl",
        request_text="Active planning task",
        preset=None,
        issue_number=501,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/501",
        title="Active planning task",
        initial_status="PLANNING",
    )
    assert t_plan is not None
    store.log_event(t_plan.id, "PLANNING", "plan_started", "已获取规划并发槽位")

    class _FakeThread:
        def join(self):
            return None

    class _FakeHandle:
        url = "http://127.0.0.1:0"
        thread = _FakeThread()

        def stop(self):
            return None

    issue_start_called = {"count": 0}

    def _fake_issue_start(self):
        issue_start_called["count"] += 1
        return self

    with (
        patch("devflow.main.dns_fallback.install"),
        patch("devflow.main.ScheduleRunner.start", lambda self: self),
        patch("devflow.main.IssueSyncRunner.start", _fake_issue_start),
        patch("devflow.main.start_web_server", return_value=_FakeHandle()),
        patch.object(TaskStore, "recover_interrupted_on_boot", side_effect=AssertionError("cmd_web must not call recover_interrupted_on_boot")),
    ):
        rc = cmd_web(argparse.Namespace(config=str(cfg_path), host=None, port=None))

    assert rc == 0
    assert issue_start_called["count"] == 1
    assert store.get_task(t_dev.id).status == "DEVELOPING"
    assert store.get_task(t_plan.id).status == "PLANNING"
