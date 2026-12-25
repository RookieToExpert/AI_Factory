"""Offline tests for exact PR merge commit SHA resolution, idempotent merge, and deploy SHA verification."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from devflow.deploy import ReleaseExecutionError, _checkout_sha_if_moved, run_post_merge_deploy
from devflow.git_ops import (
    MergeShaUnverifiedError,
    ensure_commit_in_mirror,
    merge_pr_locked,
    resolve_pr_merge_commit,
)
from devflow.pipeline import Orchestrator
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _ok_plan


def _cp(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_merge_pr_locked_returns_pr_merge_commit_oid_even_when_main_head_moved(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]
    repo_dir = cfg.repos_dir / proj.id
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)

    pr_merge_sha = "1" * 40
    newer_main_head = "9" * 40
    expected_head = "2" * 40

    calls: list[list[str]] = []
    view_count = [0]

    def _fake_run(argv, *, cwd, env, timeout=300, check=True):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            view_count[0] += 1
            if view_count[0] == 1:
                return _cp(json.dumps({"state": "OPEN", "mergeCommit": None, "headRefOid": expected_head}))
            return _cp(json.dumps({"state": "MERGED", "mergeCommit": {"oid": pr_merge_sha}, "headRefOid": expected_head}))
        if argv[:3] == ["gh", "pr", "merge"]:
            return _cp("Merged")
        if argv[:3] == ["git", "cat-file", "-e"]:
            assert argv[3] == f"{pr_merge_sha}^{{commit}}"
            return _cp("")
        if argv[:2] == ["git", "rev-parse"]:
            # Simulate main HEAD already moved to another commit
            return _cp(newer_main_head)
        raise AssertionError(f"unexpected command: {argv}")

    with (
        patch("devflow.git_ops._run", side_effect=_fake_run),
        patch("devflow.git_ops.ensure_clean_mirror", return_value=repo_dir),
    ):
        sha = merge_pr_locked(cfg, proj, 12, expected_head)

    assert sha == pr_merge_sha
    assert sha != newer_main_head
    assert any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_resolve_pr_merge_commit_retries_and_rejects_invalid_or_empty_oid(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]
    valid_sha = "abcdef0123456789abcdef0123456789abcdef01"

    sleeps: list[float] = []
    seq = [
        _cp(json.dumps({"state": "MERGED", "mergeCommit": None})),
        _cp(json.dumps({"state": "MERGED", "mergeCommit": {"oid": ""}})),
        _cp(json.dumps({"state": "MERGED", "mergeCommit": {"oid": valid_sha}})),
    ]
    with patch("devflow.git_ops._run", side_effect=seq):
        got = resolve_pr_merge_commit(cfg, proj, 9, attempts=5, sleep=sleeps.append)
    assert got == valid_sha
    assert len(sleeps) == 2

    # Non-40-hex oid fails with MergeShaUnverifiedError
    sleeps.clear()
    bad_seq = [_cp(json.dumps({"state": "MERGED", "mergeCommit": {"oid": "not-a-sha"}})) for _ in range(3)]
    with patch("devflow.git_ops._run", side_effect=bad_seq):
        with pytest.raises(MergeShaUnverifiedError):
            resolve_pr_merge_commit(cfg, proj, 9, attempts=3, sleep=sleeps.append)
    assert len(sleeps) == 2

    # Empty oid fails with MergeShaUnverifiedError
    with patch("devflow.git_ops._run", return_value=_cp(json.dumps({"state": "MERGED", "mergeCommit": None}))):
        with pytest.raises(MergeShaUnverifiedError):
            resolve_pr_merge_commit(cfg, proj, 9, attempts=2, sleep=lambda _: None)


def test_ensure_commit_in_mirror_fetches_once_or_raises_unverified(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]
    repo_dir = cfg.repos_dir / proj.id
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    sha = "a" * 40

    # Missing initially -> fetch succeeds -> second cat-file succeeds
    calls: list[list[str]] = []
    cat_results = [_cp("", rc=1), _cp("", rc=0)]

    def _run_fetch_ok(argv, *, cwd, env, timeout=300, check=True):
        calls.append(list(argv))
        if argv[:3] == ["git", "cat-file", "-e"]:
            return cat_results.pop(0)
        if "fetch" in argv and sha in argv:
            return _cp("")
        raise AssertionError(f"unexpected cmd: {argv}")

    with patch("devflow.git_ops._run", side_effect=_run_fetch_ok):
        assert ensure_commit_in_mirror(cfg, proj, sha) == repo_dir
    assert any("fetch" in c and sha in c for c in calls)

    # Still missing after fetch -> MergeShaUnverifiedError
    def _run_fetch_fail(argv, *, cwd, env, timeout=300, check=True):
        if argv[:3] == ["git", "cat-file", "-e"]:
            return _cp("", rc=1)
        if "fetch" in argv:
            return _cp("", stderr="no such object", rc=1)
        raise AssertionError(f"unexpected cmd: {argv}")

    with patch("devflow.git_ops._run", side_effect=_run_fetch_fail):
        with pytest.raises(MergeShaUnverifiedError):
            ensure_commit_in_mirror(cfg, proj, sha)


def test_merge_pr_locked_is_idempotent_when_pr_already_merged(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]
    repo_dir = cfg.repos_dir / proj.id
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)

    pr_merge_sha = "3" * 40
    expected_head = "4" * 40
    calls: list[list[str]] = []

    def _fake_run(argv, *, cwd, env, timeout=300, check=True):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            return _cp(
                json.dumps(
                    {
                        "state": "MERGED",
                        "mergeCommit": {"oid": pr_merge_sha},
                        "headRefOid": expected_head,
                    }
                )
            )
        if argv[:3] == ["gh", "pr", "merge"]:
            raise AssertionError("gh pr merge must NOT be called when PR is already MERGED")
        if argv[:3] == ["git", "cat-file", "-e"]:
            return _cp("")
        raise AssertionError(f"unexpected cmd: {argv}")

    with (
        patch("devflow.git_ops._run", side_effect=_fake_run),
        patch("devflow.git_ops.ensure_clean_mirror", return_value=repo_dir),
    ):
        sha = merge_pr_locked(cfg, proj, 15, expected_head)

    assert sha == pr_merge_sha
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_pipeline_pauses_without_writing_merged_sha_on_unverified_error(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner(
        [{"status": "ok", "release_note": "ok", "risk_check": "ok", "acceptance_checks": ["ok"], "question": ""}]
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt-unv"
    wt.mkdir()
    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-unv",
        thread_id="r-unv",
        project_id="rayctl",
        request_text="fix",
        preset=None,
    )
    store.update_task(
        t.id,
        status="RELEASING",
        project_id="rayctl",
        plan_json=json.dumps(_ok_plan()),
        worktree_path=str(wt),
        branch_name="devflow/unv",
        base_sha="base123",
        head_sha="head123",
        pr_number=21,
        pr_url="https://github.com/example/rayctl/pull/21",
    )

    with (
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head123", "base123")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", side_effect=MergeShaUnverifiedError("oid missing")),
    ):
        res = orch.run_delivery_stages(t.id, start_stage="RELEASING")

    assert res.status == "NEEDS_USER"
    assert res.paused_stage == "RELEASING"
    assert res.merged_sha is None
    assert "PR 已合并但未能确认合并提交" in (res.last_question or "")


def test_deploy_checkout_sha_if_moved_raises_instead_of_falling_back_to_head(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, text=True, capture_output=True
    ).stdout.strip()
    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "app.txt").write_text("v1", encoding="utf-8")
    git("add", "app.txt")
    git("commit", "-m", "v1")

    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]

    # Non-existent SHA raises ReleaseExecutionError and does NOT yield repo_dir
    yielded: list[Path] = []
    with pytest.raises(ReleaseExecutionError, match="无法确认目标提交.*禁止退回默认分支 HEAD"):
        with _checkout_sha_if_moved(cfg, repo, "f" * 40) as work_dir:
            yielded.append(work_dir)
    assert yielded == []

    # Empty SHA on a git repo also raises ReleaseExecutionError
    with pytest.raises(ReleaseExecutionError, match="禁止退回默认分支 HEAD"):
        with _checkout_sha_if_moved(cfg, repo, "") as work_dir:
            yielded.append(work_dir)
    assert yielded == []

    # Through run_post_merge_deploy, command is never executed
    marker = tmp_path / "should_not_exist.txt"
    recipe = {"type": "command", "commands": [["touch", str(marker)]]}
    with pytest.raises(ReleaseExecutionError):
        run_post_merge_deploy(cfg, proj, repo, "e" * 40, recipe=recipe)
    assert not marker.exists()
