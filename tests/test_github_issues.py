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
    IssueSyncRunner,
    build_issue_task_payload,
    evaluate_issue_candidate,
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

    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_StageRunner(), registry=ProcessRegistry())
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
