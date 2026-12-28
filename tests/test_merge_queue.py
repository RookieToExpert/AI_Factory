from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import patch

import pytest

from devflow.config import AppConfig, FeishuConfig, PipelineConfig, ProjectConfig, ProxyConfig, load_config
from devflow.git_ops import (
    MergeConflictError,
    TestReport,
    merge_default_into_worktree,
    push_worktree_branch as real_push_worktree_branch,
    rebase_worktree_onto_default,
    reset_worktree_head,
)
from devflow.github_issues import format_issue_lifecycle_comment
from devflow.pipeline import Orchestrator
from devflow.prompts import build_dev_prompt
from devflow.runners import ModelRateLimitError, ProcessRegistry, RunResult
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, _make_cfg, _msg, _ok_plan


def test_same_project_dev_runs_in_parallel_while_merge_is_serialized(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    # Barrier(2) proves BOTH tasks enter DEVELOPING simultaneously on the same project!
    dev_barrier = threading.Barrier(2, timeout=5)
    merge_active = 0
    max_merge_concurrent = 0
    merge_guard = threading.Lock()

    class ParallelRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                dev_barrier.wait()
                return RunResult(
                    {"status": "ok", "summary": "done", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    def fake_merge(_cfg, _proj, pr_number, _sha):
        nonlocal merge_active, max_merge_concurrent
        with merge_guard:
            merge_active += 1
            max_merge_concurrent = max(max_merge_concurrent, merge_active)
        time.sleep(0.15)
        with merge_guard:
            merge_active -= 1
        return f"merged-{pr_number}"

    orch = Orchestrator(cfg, store, notifier, runner=ParallelRunner(), registry=ProcessRegistry())

    def fake_create_wt(_cfg, _proj, task_id, _slug):
        p = tmp_path / f"wt-{task_id}"
        p.mkdir(exist_ok=True)
        return p, f"devflow/{task_id}", "base111"

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", side_effect=fake_create_wt),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head222", "diff", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", side_effect=[(1, "https://example/1"), (2, "https://example/2")]),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", side_effect=fake_merge),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("p1", "rayctl feature 1"))
        orch.handle_incoming(_msg("p2", "rayctl feature 2"))
        t1 = threading.Thread(target=orch.handle_incoming, args=(_msg("g1", "go", root_id="p1"),))
        t2 = threading.Thread(target=orch.handle_incoming, args=(_msg("g2", "go", root_id="p2"),))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

    tasks = store.list_tasks(10)
    assert all(t.status == "DONE" for t in tasks)
    assert max_merge_concurrent == 1


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), "-c", "user.email=test@example.invalid", "-c", "user.name=test", *args],
        text=True,
    ).strip()


def test_rebase_worktree_onto_default_clean_and_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    mirror = tmp_path / "repos" / "demo"
    subprocess.run(["git", "clone", "-q", str(bare), str(mirror)], check=True)
    (mirror / "shared.txt").write_text("line1\n", encoding="utf-8")
    _git(mirror, "add", "shared.txt")
    _git(mirror, "commit", "-qm", "init")
    _git(mirror, "branch", "-M", "main")
    _git(mirror, "push", "-qu", "origin", "main")

    # Feature worktree 1 (non-conflicting file)
    wt1 = tmp_path / "wt1"
    _git(mirror, "worktree", "add", "-q", "-b", "feat/one", str(wt1), "origin/main")
    (wt1 / "feature_one.txt").write_text("one\n", encoding="utf-8")
    _git(wt1, "add", "feature_one.txt")
    _git(wt1, "commit", "-qm", "feat one")
    _git(wt1, "push", "-qu", "origin", "HEAD:refs/heads/feat/one")

    # Feature worktree 2 (conflicting edit to shared.txt)
    wt2 = tmp_path / "wt2"
    _git(mirror, "worktree", "add", "-q", "-b", "feat/two", str(wt2), "origin/main")
    (wt2 / "shared.txt").write_text("line1-from-two\n", encoding="utf-8")
    _git(wt2, "add", "shared.txt")
    _git(wt2, "commit", "-qm", "feat two")

    # Another PR advances origin/main on shared.txt
    (mirror / "shared.txt").write_text("line1-from-main\n", encoding="utf-8")
    _git(mirror, "add", "shared.txt")
    _git(mirror, "commit", "-qm", "advance main")
    _git(mirror, "push", "-qu", "origin", "main")
    new_main = _git(mirror, "rev-parse", "origin/main")

    cfg = AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(),
        projects={},
    )
    proj = ProjectConfig("demo", "Demo", (), "owner/demo", "main", "", "", ())
    monkeypatch.setattr("devflow.git_ops.ensure_clean_mirror", lambda _c, _p: mirror)
    monkeypatch.setattr("devflow.git_ops._git_auth_args", lambda: ["git"])

    # Clean auto-rebase succeeds and pushes new SHA
    did_rebase, new_sha, origin_base = rebase_worktree_onto_default(cfg, proj, wt1, "feat/one")
    assert did_rebase is True
    assert origin_base == new_main
    assert new_sha == _git(wt1, "rev-parse", "HEAD")
    assert (wt1 / "shared.txt").read_text(encoding="utf-8") == "line1-from-main\n"
    assert (wt1 / "feature_one.txt").read_text(encoding="utf-8") == "one\n"

    # Conflicting rebase aborts cleanly and raises RuntimeError
    with pytest.raises(RuntimeError, match="合并冲突"):
        rebase_worktree_onto_default(cfg, proj, wt2, "feat/two")
    assert _git(wt2, "status", "--porcelain") == ""


def test_rebased_failing_tests_block_merge(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class SimpleRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                return RunResult(
                    {"status": "ok", "summary": "done", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=SimpleRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-rb"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/rb", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff", "hash1")),
        patch("devflow.pipeline.run_project_tests", side_effect=[TestReport(True, "ok", "ok"), TestReport(False, "FAIL after rebase", "boom")]),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(99, "https://example/99")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(True, "head2", "base2")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked") as mock_merge,
    ):
        orch.handle_incoming(_msg("rb1", "rayctl fix rb"))
        orch.handle_incoming(_msg("rb2", "go", root_id="rb1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="rb1", parent_id=None)
        assert task is not None
        assert task.status == "NEEDS_USER"
        assert "rebase" in (task.last_question or "")
        mock_merge.assert_not_called()



def test_rebase_conflict_automatically_bounces_back_to_dev_and_merges(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    seen_dev_prompts: list[str] = []

    class ConflictFixRunner:
        def run_structured(self, *, stage, role_cfg, prompt, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                seen_dev_prompts.append(prompt)
                return RunResult(
                    {"status": "ok", "summary": "resolved conflict", "changed_files": ["app.js"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "merged cleanly", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=ConflictFixRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-conflict"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/c1", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("head1", "diff1", "hash1"), ("head2", "diff2", "hash2")]),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(55, "https://example/55")),
        patch("devflow.pipeline.rebase_worktree_onto_default", side_effect=[RuntimeError("UU app.js 合并冲突"), (False, "head2", "base2")]),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged55") as mock_merge,
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("cf1", "rayctl fix conflict"))
        orch.handle_incoming(_msg("cf2", "go", root_id="cf1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="cf1", parent_id=None)
        assert task is not None
        assert task.status == "DONE"
        assert task.rework_count == 0
        assert task.conflict_rework_count == 1
        assert len(seen_dev_prompts) == 2
        assert "UU app.js" in seen_dev_prompts[1]
        assert "专门解决合并冲突" in seen_dev_prompts[1]
        assert "git merge --no-edit origin/main" in seen_dev_prompts[1]
        assert "切勿推倒重写原功能" in seen_dev_prompts[1]
        dev_msgs = [m["text"] for m in notifier.posts if m["role"] == "dev"]
        assert any("开始解决与最新" in t for t in dev_msgs)
        assert any("合并冲突已解决并通过测试" in t for t in dev_msgs)
        mock_merge.assert_called_once_with(cfg, cfg.projects["rayctl"], 55, "head2")


def test_push_branch_force_with_lease_recovers_from_deleted_remote_branch(tmp_path: Path):
    import os
    import subprocess
    from devflow.git_ops import _push_branch_force_with_lease

    remote = tmp_path / "origin.git"
    local = tmp_path / "local"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(local)], check=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    (local / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=local, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=local, env=env, check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=local, env=env, check=True)

    branch = "devflow/df-1208-001-task"
    # 1. Push initial branch so local repo records refs/remotes/origin/<branch>
    subprocess.run(["git", "checkout", "-qb", branch], cwd=local, env=env, check=True)
    (local / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "v1"], cwd=local, env=env, check=True)
    subprocess.run(["git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], cwd=local, env=env, check=True)
    subprocess.run(["git", "fetch", "-q", "origin"], cwd=local, env=env, check=True)

    # 2. Simulate GitHub deleting the remote branch after PR merge while local tracking ref stays stale
    subprocess.run(["git", "branch", "-D", branch], cwd=remote, env=env, check=True)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=local, env=env, check=True)
    subprocess.run(["git", "branch", "-D", branch], cwd=local, env=env, check=True)
    subprocess.run(["git", "checkout", "-qb", branch], cwd=local, env=env, check=True)
    (local / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "v2"], cwd=local, env=env, check=True)

    # Plain --force-with-lease would fail with "(stale info)"; helper must succeed
    _push_branch_force_with_lease(local, branch, env)
    pushed_sha = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}"], cwd=remote, capture_output=True, text=True, check=True
    ).stdout.strip()
    local_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=local, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert pushed_sha == local_sha

    # 3. Rewrite commit on existing remote branch -> force-with-lease must still succeed
    (local / "a.txt").write_text("v3\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "v3", "--amend"], cwd=local, env=env, check=True)
    _push_branch_force_with_lease(local, branch, env)
    pushed_sha_2 = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}"], cwd=remote, capture_output=True, text=True, check=True
    ).stdout.strip()
    local_sha_2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=local, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert pushed_sha_2 == local_sha_2


def test_rebase_worktree_distinguishes_non_conflict_failure_from_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mirror = tmp_path / "repos" / "demo"
    mirror.mkdir(parents=True)
    wt = tmp_path / "wt-err"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")

    cfg = AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(),
        projects={},
    )
    proj = ProjectConfig("demo", "Demo", (), "owner/demo", "main", "", "", ())
    monkeypatch.setattr("devflow.git_ops.ensure_clean_mirror", lambda _c, _p: mirror)

    def make_fake_run(sync_stderr: str, status_stdout: str):
        def fake_run(cmd, *, cwd, env, timeout=120, check=True):
            if cmd[:2] == ["git", "rev-parse"] and cmd[2] == "origin/main":
                return subprocess.CompletedProcess(cmd, 0, "aaa111\n", "")
            if cmd[:2] == ["git", "rev-parse"] and cmd[2] == "HEAD":
                return subprocess.CompletedProcess(cmd, 0, "bbb222\n", "")
            if "merge-base" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            if ("merge" in cmd or "rebase" in cmd) and "--abort" not in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", sync_stderr)
            if cmd[:3] == ["git", "status", "--short"]:
                return subprocess.CompletedProcess(cmd, 0, status_stdout, "")
            if "--abort" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected git cmd: {cmd}")
        return fake_run

    # 1. Default squash/merge mode: non-conflict failure raises RuntimeError (NOT MergeConflictError)
    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("Committer identity unknown\n*** Please tell me who you are.", ""),
    )
    with pytest.raises(RuntimeError) as exc_info:
        rebase_worktree_onto_default(cfg, proj, wt, "feat/id")
    assert not isinstance(exc_info.value, MergeConflictError)
    msg = str(exc_info.value)
    assert "合并失败" in msg
    assert "存在合并冲突" not in msg
    assert "Committer identity unknown" in msg

    # 2. Default squash/merge mode: conflict reported via stderr CONFLICT raises MergeConflictError
    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("CONFLICT (content): Merge conflict in app.py", ""),
    )
    with pytest.raises(MergeConflictError) as exc_info2:
        rebase_worktree_onto_default(cfg, proj, wt, "feat/conflict")
    msg2 = str(exc_info2.value)
    assert "存在合并冲突" in msg2
    assert "CONFLICT (content)" in msg2

    # 3. Explicit merge_method="rebase" retains linear rebase path & error distinction
    cfg_rebase = AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(merge_method="rebase"),
        projects={},
    )
    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("Committer identity unknown", ""),
    )
    with pytest.raises(RuntimeError) as exc_info3:
        rebase_worktree_onto_default(cfg_rebase, proj, wt, "feat/rb-id")
    assert not isinstance(exc_info3.value, MergeConflictError)
    assert "rebase 失败" in str(exc_info3.value)

    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("CONFLICT (content): Merge conflict in app.py", ""),
    )
    with pytest.raises(MergeConflictError) as exc_info4:
        rebase_worktree_onto_default(cfg_rebase, proj, wt, "feat/rb-conflict")
    assert "存在合并冲突" in str(exc_info4.value)


def test_rebase_conflict_persists_across_429_pause_and_resume_cold_and_warm(tmp_path: Path):
    """AUDITING(approved) -> RELEASING(rebase_conflict) -> dev-r2 429 pause -> resume (cold & warm)."""
    for use_warm_session in (False, True):
        sub_dir = tmp_path / ("warm" if use_warm_session else "cold")
        sub_dir.mkdir()
        cfg = _make_cfg(sub_dir, notify_mode="verbose")
        store = TaskStore(cfg.db_path)
        notifier = FakeNotifier(cfg.feishu)
        seen_dev_prompts: list[str] = []
        dev_calls = 0

        class RateLimitAfterConflictRunner:
            def run_structured(self, *, stage, role_cfg, prompt, resume_session_id=None, **kwargs):
                nonlocal dev_calls
                if stage == "plan":
                    return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
                if stage.startswith("dev-"):
                    dev_calls += 1
                    seen_dev_prompts.append(prompt)
                    if dev_calls == 2:
                        # Second dev call (conflict fix round) hits upstream 429 before making progress
                        raise ModelRateLimitError("HTTP 429 rate_limit_exceeded", had_progress=False)
                    sid = "codex-warm-sid-1" if use_warm_session else None
                    return RunResult(
                        {"status": "ok", "summary": f"dev-call-{dev_calls}", "changed_files": ["conflict_file.py"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                        "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort, session_id=sid,
                    )
                if stage.startswith("audit-"):
                    return RunResult(
                        {"status": "approved", "summary": "LGTM-clean", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                        "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                    )
                return RunResult(
                    {"status": "ok", "release_note": "merged", "risk_check": "ok", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )

        orch = Orchestrator(cfg, store, notifier, runner=RateLimitAfterConflictRunner(), registry=ProcessRegistry())
        wt = sub_dir / "wt-429"
        wt.mkdir()
        conflict_detail = "UU conflict_file.py 存在合并冲突"
        with (
            patch("devflow.pipeline.ensure_clean_mirror", return_value=sub_dir / "repos/rayctl") as mock_mirror,
            patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/c429", "base1")),
            patch("devflow.pipeline.commit_worktree_changes", side_effect=[("head1", "diff1", "hash1"), ("head2", "diff2", "hash2")]),
            patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
            patch("devflow.pipeline.push_and_upsert_pr", return_value=(77, "https://example/77")),
            patch("devflow.pipeline.rebase_worktree_onto_default", side_effect=[RuntimeError(conflict_detail), (False, "head2", "base2")]),
            patch("devflow.pipeline.verify_release_checkout"),
            patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
            patch("devflow.pipeline.merge_pr_locked", return_value="merged77") as mock_merge,
            patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
            patch("devflow.pipeline.remove_worktree"),
        ):
            orch.handle_incoming(_msg("r429-1", "rayctl fix 429"))
            orch.handle_incoming(_msg("r429-2", "go", root_id="r429-1"))
            paused = store.find_by_thread_or_root(thread_id=None, root_id="r429-1", parent_id=None)
            assert paused is not None
            assert paused.status == "NEEDS_USER"
            assert paused.paused_stage == "DEVELOPING"
            assert "429" in (paused.last_question or "")
            assert "rebase" not in (paused.last_question or "").lower()
            assert paused.last_review is not None
            assert paused.last_review["status"] == "changes_requested"
            assert paused.last_review["source"] == "merge_conflict"
            assert any(conflict_detail in item for item in paused.last_review.get("blocking_issues", []))

            # User replies 继续 to resume
            mirror_calls_before = mock_mirror.call_count
            orch.handle_incoming(_msg("r429-3", "继续", root_id="r429-1"))
            done = store.find_by_thread_or_root(thread_id=None, root_id="r429-1", parent_id=None)
            assert done is not None
            assert done.status == "DONE"
            assert mock_mirror.call_count > mirror_calls_before
            mock_merge.assert_called_once_with(cfg, cfg.projects["rayctl"], 77, "head2")

            # Verify resumed dev prompt (3rd dev call) has conflict context, no stale LGTM, and no duplication
            assert len(seen_dev_prompts) == 3
            resumed_prompt = seen_dev_prompts[2]
            assert conflict_detail in resumed_prompt
            assert resumed_prompt.count(conflict_detail) == 1
            assert "LGTM-clean" not in resumed_prompt
            assert "审核打回意见" not in resumed_prompt
            if use_warm_session:
                assert "仅做合并冲突解决与复测" in resumed_prompt
                assert "合并队列冲突自动修复" in resumed_prompt
            else:
                assert "专门解决合并冲突" in resumed_prompt

            # Verify final AUDITING result overwrote last_review_json back to approved
            assert done.last_review is not None
            assert done.last_review["status"] == "approved"
            assert done.last_review.get("source") != "rebase_conflict"

            # Verify supervisor resume notification used conflict-resolution wording
            sup_msgs = [m["text"] for m in notifier.posts if m["role"] == "supervisor"]
            assert any("解决与最新主干的合并冲突" in t for t in sup_msgs)


def test_rebase_conflict_restores_after_boot_recovery(tmp_path: Path):
    """rebase_conflict -> boot recovery overwrites last_question -> resume still restores conflict mode."""
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    seen_dev_prompts: list[str] = []

    class ResumeRunner:
        def run_structured(self, *, stage, role_cfg, prompt, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                seen_dev_prompts.append(prompt)
                return RunResult(
                    {"status": "ok", "summary": "resolved after reboot", "changed_files": ["boot.py"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=ResumeRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-boot"
    wt.mkdir()
    conflict_detail = "UU boot.py 合并冲突"

    # Seed a task that bounced back from RELEASING(rebase_conflict) into DEVELOPING right before crash
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("boot-1", "rayctl boot test"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="boot-1", parent_id=None)
    assert task is not None
    import json
    conflict_note = (
        "合并队列检测到与最新 `origin/main` 存在代码冲突（本地 `origin/main` 引用已同步至最新）。"
        f"请直接在当前工作区执行 `git merge origin/main` 解决所有冲突。\n\n冲突详情：\n{conflict_detail}"
    )
    store.update_task(
        task.id,
        status="DEVELOPING",
        paused_stage=None,
        worktree_path=str(wt),
        branch_name="devflow/boot",
        base_sha="base1",
        head_sha="head1",
        last_diff_hash="hash1",
        dev_round=1,
        rework_count=1,
        pr_number=88,
        pr_url="https://example/88",
        last_review_json=json.dumps(
            {
                "status": "changes_requested",
                "source": "rebase_conflict",
                "summary": "合并队列与最新 main 存在代码冲突",
                "blocking_issues": [conflict_note],
                "non_blocking_notes": [],
                "question": "",
            },
            ensure_ascii=False,
        ),
    )

    # Simulate daemon restart overwriting last_question with reboot text
    recovered = store.recover_interrupted_on_boot()
    assert len(recovered) == 1
    assert recovered[0].status == "NEEDS_USER"
    assert recovered[0].paused_stage == "DEVELOPING"
    assert "rebase" not in (recovered[0].last_question or "").lower()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl") as mock_mirror,
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head2", "diff2", "hash2")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(88, "https://example/88")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head2", "base2")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged88"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("boot-2", "继续", root_id="boot-1"))

    final = store.get_task(task.id)
    assert final is not None
    assert final.status == "DONE"
    assert mock_mirror.call_count >= 1
    assert len(seen_dev_prompts) == 1
    assert conflict_detail in seen_dev_prompts[0]
    assert seen_dev_prompts[0].count(conflict_detail) == 1
    assert "专门解决合并冲突" in seen_dev_prompts[0]
    assert "审核打回意见" not in seen_dev_prompts[0]
    dev_msgs = [m["text"] for m in notifier.posts if m["role"] == "dev"]
    assert any("开始解决与最新" in t for t in dev_msgs)


def test_dev_test_failed_persists_across_429_pause_and_clears_on_pass(tmp_path: Path):
    """DEVELOPING test_failed -> next round hits 429 -> resume retains last_test_output and clears on pass."""
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    seen_dev_prompts: list[str] = []
    dev_calls = 0

    class TestFailThen429Runner:
        def run_structured(self, *, stage, role_cfg, prompt, **kwargs):
            nonlocal dev_calls
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                dev_calls += 1
                seen_dev_prompts.append(prompt)
                if dev_calls == 2:
                    raise ModelRateLimitError("HTTP 429 quota", had_progress=False)
                return RunResult(
                    {"status": "ok", "summary": f"dev-{dev_calls}", "changed_files": ["a.py"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=TestFailThen429Runner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-tf"
    wt.mkdir()
    failing_output = "AssertionError: expected 42 got 0 in tests/test_core.py"
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/tf", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("head1", "diff1", "hash1"), ("head2", "diff2", "hash2")]),
        patch("devflow.pipeline.run_project_tests", side_effect=[TestReport(False, "1 failed", failing_output), TestReport(True, "all passed", "ok")]),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(66, "https://example/66")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head2", "base1")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged66"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("tf-1", "rayctl fix tf"))
        orch.handle_incoming(_msg("tf-2", "go", root_id="tf-1"))
        paused = store.find_by_thread_or_root(thread_id=None, root_id="tf-1", parent_id=None)
        assert paused is not None
        assert paused.status == "NEEDS_USER"
        assert paused.last_review is not None
        assert paused.last_review["status"] == "changes_requested"
        assert paused.last_review["source"] == "test_failed"
        assert failing_output in paused.last_review.get("test_output", "")
        tf_events = [e for e in store.list_events(paused.id, limit=50) if e["kind"] == "test_failed"]
        import json
        assert tf_events and failing_output in json.loads(tf_events[-1]["payload_json"]).get("output", "")

        orch.handle_incoming(_msg("tf-3", "继续", root_id="tf-1"))
        done = store.get_task(paused.id)
        assert done is not None
        assert done.status == "DONE"
        assert len(seen_dev_prompts) == 3
        resumed_prompt = seen_dev_prompts[2]
        assert failing_output in resumed_prompt
        assert "专门解决合并冲突" not in resumed_prompt
        assert done.last_review is not None
        assert done.last_review["status"] == "approved"
        assert "test_output" not in done.last_review


def test_rebased_test_failure_persists_output_and_is_not_misclassified_as_conflict(tmp_path: Path):
    """RELEASING auto-rebase succeeds then test fails -> pause -> resume keeps test_output and is NOT conflict mode."""
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    seen_dev_prompts: list[str] = []

    class RebaseTestFailRunner:
        def run_structured(self, *, stage, role_cfg, prompt, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                seen_dev_prompts.append(prompt)
                return RunResult(
                    {"status": "ok", "summary": "fixed after rebase", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM-before-rebase", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=RebaseTestFailRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-rbtf"
    wt.mkdir()
    rebased_fail_out = "FAIL TestRebaseRegression: missing symbol NewHelper"
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/rbtf", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("head1", "diff1", "hash1"), ("head3", "diff3", "hash3")]),
        patch(
            "devflow.pipeline.run_project_tests",
            side_effect=[
                TestReport(True, "ok", "ok"),
                TestReport(False, "FAIL after rebase", rebased_fail_out),
                TestReport(True, "ok after fix", "ok"),
            ],
        ),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(99, "https://example/99")),
        patch("devflow.pipeline.rebase_worktree_onto_default", side_effect=[(True, "head2", "base2"), (False, "head3", "base2")]),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged99"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("rbtf-1", "rayctl fix rbtf"))
        orch.handle_incoming(_msg("rbtf-2", "go", root_id="rbtf-1"))
        paused = store.find_by_thread_or_root(thread_id=None, root_id="rbtf-1", parent_id=None)
        assert paused is not None
        assert paused.status == "NEEDS_USER"
        assert paused.paused_stage == "DEVELOPING"
        assert paused.head_sha == "head2"
        assert paused.base_sha == "base2"
        assert paused.last_review is not None
        assert paused.last_review["status"] == "changes_requested"
        assert paused.last_review["source"] == "merge_test_failed"
        assert rebased_fail_out in paused.last_review.get("test_output", "")

        # Resume -> must NOT be misclassified as merge conflict, must include rebased_fail_out and no stale LGTM
        orch.handle_incoming(_msg("rbtf-3", "继续", root_id="rbtf-1"))
        done = store.get_task(paused.id)
        assert done is not None
        assert done.status == "DONE"
        assert len(seen_dev_prompts) == 2
        resumed_prompt = seen_dev_prompts[1]
        assert rebased_fail_out in resumed_prompt
        assert "专门解决合并冲突" not in resumed_prompt
        assert "LGTM-before-rebase" not in resumed_prompt
        sup_msgs = [m["text"] for m in notifier.posts if m["role"] == "supervisor"]
        assert not any("解决与最新主干的合并冲突" in t for t in sup_msgs)


def test_build_dev_prompt_ignores_approved_and_deduplicates_rebase_conflict(tmp_path: Path):
    proj = ProjectConfig("demo", "Demo", (), "owner/demo", "main", "python", "", (("pytest",),))
    approved_prompt = build_dev_prompt(
        project=proj,
        plan={"title": "t"},
        user_notes=[],
        review_feedback={"status": "approved", "summary": "LGTM", "blocking_issues": []},
        attempt=2,
    )
    assert "LGTM" not in approved_prompt
    assert "审核打回意见" not in approved_prompt

    conflict_note = "UU src/main.py 冲突详情"
    conflict_prompt = build_dev_prompt(
        project=proj,
        plan={"title": "t"},
        user_notes=[],
        review_feedback={
            "status": "changes_requested",
            "source": "rebase_conflict",
            "summary": "合并冲突",
            "blocking_issues": [conflict_note],
            "test_output": "AssertionError: boom",
        },
        attempt=2,
    )
    assert "专门解决合并冲突" in conflict_prompt
    assert conflict_prompt.count(conflict_note) == 1
    assert "审核打回意见" not in conflict_prompt
    assert "AssertionError: boom" in conflict_prompt


def test_audit_hard_guard_and_terminal_reopen_clear_stale_approved(tmp_path: Path):
    """(1) AUDITING approved with failing tests persists changes_requested; (2) terminal FOLLOWUP clears last_review_json."""
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class GuardRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM-erroneous", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            raise ModelRateLimitError("HTTP 429 pause", had_progress=False)

    orch = Orchestrator(cfg, store, notifier, runner=GuardRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-guard"
    wt.mkdir()
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("grd-1", "rayctl guard test"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="grd-1", parent_id=None)
    assert task is not None
    store.update_task(
        task.id,
        status="NEEDS_USER",
        paused_stage="AUDITING",
        worktree_path=str(wt),
        branch_name="devflow/grd",
        base_sha="base1",
        head_sha="head1",
        dev_round=1,
        pr_number=11,
        pr_url="https://example/11",
    )
    with (
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(False, "1 failed", "FAILED test_x")),
    ):
        orch.run_delivery_stages(task.id, start_stage="AUDITING")

    after_guard = store.get_task(task.id)
    assert after_guard is not None
    assert after_guard.last_review is not None
    assert after_guard.last_review["status"] == "changes_requested"
    assert any("编排器独立测试未通过" in item for item in after_guard.last_review.get("blocking_issues", []))
    assert "FAILED test_x" in after_guard.last_review.get("test_output", "")

    # Mark task DONE with an approved last_review, then reopen via FOLLOWUP reply
    import json
    store.update_task(
        task.id,
        status="DONE",
        last_review_json=json.dumps({"status": "approved", "summary": "old-LGTM", "blocking_issues": []}),
    )
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("grd-2", "再加一个小功能", root_id="grd-1"))
    reopened = store.get_task(task.id)
    assert reopened is not None
    assert reopened.status == "AWAITING_GO"
    assert reopened.last_review is None


def test_merge_queue_incremental_merge_never_replays_resolved_r1_conflict_and_tests_before_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """AC1: Branch with resolved r1 merge commit syncs incrementally via git merge --no-edit without replaying r1 conflict;
    tests run before pushing (failing tests do NOT push); conflicting advance aborts cleanly; merge_method=rebase stays linear."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    mirror = tmp_path / "repos" / "demo"
    subprocess.run(["git", "clone", "-q", str(bare), str(mirror)], check=True)
    _git(mirror, "config", "user.name", "test")
    _git(mirror, "config", "user.email", "test@example.invalid")
    (mirror / "hot.txt").write_text("line1\nline2\n", encoding="utf-8")
    (mirror / "other.txt").write_text("base\n", encoding="utf-8")
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-qm", "init")
    _git(mirror, "branch", "-M", "main")
    _git(mirror, "push", "-qu", "origin", "main")

    # Feature branch makes r1 commit modifying hot.txt
    wt = tmp_path / "wt-merge"
    _git(mirror, "worktree", "add", "-q", "-b", "feat/inc", str(wt), "origin/main")
    (wt / "hot.txt").write_text("line1-from-feat\nline2\n", encoding="utf-8")
    _git(wt, "add", "hot.txt")
    _git(wt, "commit", "-qm", "feat r1")

    # origin/main advances modifying the SAME line of hot.txt -> conflict if replayed
    (mirror / "hot.txt").write_text("line1-from-main-1\nline2\n", encoding="utf-8")
    _git(mirror, "add", "hot.txt")
    _git(mirror, "commit", "-qm", "main advance 1")
    _git(mirror, "push", "-qu", "origin", "main")
    _git(mirror, "fetch", "origin", "main")

    # Branch resolves r1 conflict via `git merge origin/main`
    res = subprocess.run(
        ["git", "-C", str(wt), "merge", "--no-edit", "origin/main"],
        text=True,
        capture_output=True,
    )
    assert res.returncode != 0  # confirmed conflict on r1
    (wt / "hot.txt").write_text("line1-merged-both\nline2\n", encoding="utf-8")
    _git(wt, "add", "hot.txt")
    _git(wt, "commit", "--no-edit", "-q")
    _git(wt, "push", "-qu", "origin", "HEAD:refs/heads/feat/inc")
    pre_sync_remote_sha = _git(bare, "rev-parse", "refs/heads/feat/inc")

    # Now origin/main advances AGAIN with a NON-conflicting commit on other.txt
    (mirror / "other.txt").write_text("main-advance-2\n", encoding="utf-8")
    _git(mirror, "add", "other.txt")
    _git(mirror, "commit", "-qm", "main advance 2 (non-conflicting)")
    _git(mirror, "push", "-qu", "origin", "main")
    _git(mirror, "fetch", "origin", "main")
    main_2_sha = _git(mirror, "rev-parse", "origin/main")

    cfg = AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(merge_method="squash"),
        projects={},
    )
    proj = ProjectConfig("demo", "Demo", (), "owner/demo", "main", "", "", ())
    monkeypatch.setattr("devflow.git_ops.ensure_clean_mirror", lambda _c, _p: mirror)
    monkeypatch.setattr("devflow.git_ops._git_auth_args", lambda: ["git"])

    # push=False creates local merge commit WITHOUT replaying r1 conflict and WITHOUT pushing yet
    did_sync, new_head, origin_base = merge_default_into_worktree(cfg, proj, wt, "feat/inc", push=False)
    assert did_sync is True
    assert origin_base == main_2_sha
    assert new_head == _git(wt, "rev-parse", "HEAD")
    assert (wt / "hot.txt").read_text(encoding="utf-8") == "line1-merged-both\nline2\n"
    assert (wt / "other.txt").read_text(encoding="utf-8") == "main-advance-2\n"
    # Merge commit has 2 parents and remote branch was NOT pushed yet
    parents = _git(wt, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3  # commit + 2 parents
    assert _git(bare, "rev-parse", "refs/heads/feat/inc") == pre_sync_remote_sha

    # Pipeline RELEASING: failing tests after merge must NOT push to remote PR branch
    cfg_pipe = _make_cfg(tmp_path / "pipe_fail")
    store_fail = TaskStore(cfg_pipe.db_path)
    notifier_fail = FakeNotifier(cfg_pipe.feishu)

    class _PassDevAuditRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                return RunResult(
                    {"status": "ok", "summary": "ok", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch_fail = Orchestrator(cfg_pipe, store_fail, notifier_fail, runner=_PassDevAuditRunner(), registry=ProcessRegistry())
    fake_wt = tmp_path / "pipe_fail" / "wt-order"
    fake_wt.mkdir(parents=True)
    call_order: list[str] = []

    def _rec_sync(*args, **kwargs):
        call_order.append(f"sync:push={kwargs.get('push')}")
        return (True, "head2", "base2")

    def _rec_test(*args, **kwargs):
        call_order.append("test")
        return TestReport(True, "ok", "ok") if call_order.count("test") == 1 else TestReport(False, "FAIL", "boom")

    def _rec_push(*args, **kwargs):
        call_order.append("push")
        return True

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "pipe_fail/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(fake_wt, "devflow/order", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff", "hash1")),
        patch("devflow.pipeline.run_project_tests", side_effect=_rec_test),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(10, "https://example/10")),
        patch("devflow.pipeline.rebase_worktree_onto_default", side_effect=_rec_sync),
        patch("devflow.pipeline.push_worktree_branch", side_effect=_rec_push),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked") as mock_merge_fail,
    ):
        orch_fail.handle_incoming(_msg("ord-1", "rayctl test order"))
        orch_fail.handle_incoming(_msg("ord-2", "go", root_id="ord-1"))
    assert "sync:push=False" in call_order
    assert "push" not in call_order
    mock_merge_fail.assert_not_called()

    # Now verify passing tests call push AFTER test in RELEASING
    call_order_ok: list[str] = []
    orch_ok = Orchestrator(cfg_pipe, store_fail, notifier_fail, runner=_PassDevAuditRunner(), registry=ProcessRegistry())
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "pipe_fail/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(fake_wt, "devflow/order2", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff", "hash1")),
        patch("devflow.pipeline.run_project_tests", side_effect=lambda *a, **k: (call_order_ok.append("test"), TestReport(True, "ok", "ok"))[1]),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(11, "https://example/11")),
        patch("devflow.pipeline.rebase_worktree_onto_default", side_effect=lambda *a, **k: (call_order_ok.append(f"sync:push={k.get('push')}"), (True, "head2", "base2"))[1]),
        patch("devflow.pipeline.push_worktree_branch", side_effect=lambda *a, **k: (call_order_ok.append("push"), True)[1]),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged11"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch_ok.handle_incoming(_msg("ord-3", "rayctl test order ok"))
        orch_ok.handle_incoming(_msg("ord-4", "go", root_id="ord-3"))
    assert call_order_ok == ["test", "sync:push=False", "test", "push"]

    # Scenario B: origin/main advances AGAIN with a conflicting edit to hot.txt -> MergeConflictError + clean abort
    (mirror / "hot.txt").write_text("line1-from-main-3\nline2\n", encoding="utf-8")
    _git(mirror, "add", "hot.txt")
    _git(mirror, "commit", "-qm", "main advance 3 (conflicting)")
    _git(mirror, "push", "-qu", "origin", "main")
    _git(mirror, "fetch", "origin", "main")

    with pytest.raises(MergeConflictError, match="合并冲突"):
        merge_default_into_worktree(cfg, proj, wt, "feat/inc", push=False)
    assert _git(wt, "status", "--porcelain") == ""

    # Scenario C: Explicit merge_method="rebase" keeps linear rebase history (1 parent)
    wt_lin = tmp_path / "wt-linear"
    _git(mirror, "worktree", "add", "-q", "-b", "feat/lin", str(wt_lin), main_2_sha)
    (wt_lin / "lin.txt").write_text("linear\n", encoding="utf-8")
    _git(wt_lin, "add", "lin.txt")
    _git(wt_lin, "commit", "-qm", "linear feat")
    cfg_rb = AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(merge_method="rebase"),
        projects={},
    )
    did_rb, rb_head, _ = merge_default_into_worktree(cfg_rb, proj, wt_lin, "feat/lin", push=False)
    assert did_rb is True
    rb_parents = _git(wt_lin, "rev-list", "--parents", "-n", "1", rb_head).split()
    assert len(rb_parents) == 2  # linear commit: 1 parent


def test_conflict_rework_isolated_from_code_rework_and_sqlite_migration(tmp_path: Path):
    """AC2: conflict_rework_count is isolated from rework_count; max_conflict_rework defaults to 4 and supports YAML;
    hitting max_conflict_rework pauses NEEDS_USER and retry grants 1 fresh pass; legacy DB migrates idempotently."""
    import sqlite3
    import yaml

    assert PipelineConfig().max_conflict_rework == 4

    # 1. YAML config parsing & validation for pipeline.max_conflict_rework and project.max_dev_concurrency
    cfg_yaml = tmp_path / "cfg_conflict.yaml"
    cfg_yaml.write_text(
        yaml.safe_dump(
            {
                "data_dir": str(tmp_path / "data"),
                "feishu": {"chat_id": "c1", "owner_open_id": "u1", "bots": {}},
                "roles": {
                    "supervisor": {"cli": "agy", "model": "m", "effort": "high"},
                    "dev": {"cli": "codex", "model": "m", "effort": "high"},
                    "audit": {"cli": "codex", "model": "m", "effort": "high"},
                    "release": {"cli": "codex", "model": "m", "effort": "medium"},
                },
                "pipeline": {"max_rework": 2, "max_conflict_rework": 3},
                "projects": {
                    "demo": {
                        "label": "Demo",
                        "repository": "owner/demo",
                        "max_dev_concurrency": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(cfg_yaml)
    assert loaded.pipeline.max_conflict_rework == 3
    assert loaded.projects["demo"].max_dev_concurrency == 1

    # 2. Idempotent SQLite migration on legacy DB missing conflict_rework_count
    legacy_db = tmp_path / "legacy_state.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, root_message_id TEXT NOT NULL UNIQUE,
            thread_id TEXT, project_id TEXT, request_text TEXT NOT NULL, preset TEXT,
            status TEXT NOT NULL, paused_stage TEXT, branch_name TEXT, worktree_path TEXT,
            base_sha TEXT, head_sha TEXT, pr_number INTEGER, pr_url TEXT,
            rework_count INTEGER NOT NULL DEFAULT 0, last_diff_hash TEXT, plan_json TEXT,
            last_review_json TEXT, last_question TEXT, user_notes_json TEXT NOT NULL DEFAULT '[]',
            error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO tasks(id,chat_id,root_message_id,project_id,request_text,status,rework_count,created_at,updated_at) "
        "VALUES('DF-0101-001','c','r1','rayctl','req','DONE',2,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()
    migrated_store = TaskStore(legacy_db)
    migrated_task = migrated_store.get_task("DF-0101-001")
    assert migrated_task is not None
    assert migrated_task.conflict_rework_count == 0
    assert migrated_task.rework_count == 2

    # 3. Even when rework_count == max_rework (2/2), merge conflict bounces back using conflict_rework_count
    #    and anti-false-circuit-breaker allows identical 3-dot net diff hash when conflict commit advances head_sha!
    from dataclasses import replace

    base_cfg = _make_cfg(tmp_path / "iso")
    cfg_iso = replace(base_cfg, pipeline=replace(base_cfg.pipeline, max_rework=2, max_conflict_rework=2))
    store = TaskStore(cfg_iso.db_path)
    notifier = FakeNotifier(cfg_iso.feishu)
    audit_calls = 0

    class _IsoRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            nonlocal audit_calls
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                return RunResult(
                    {"status": "ok", "summary": "fixed", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                audit_calls += 1
                if audit_calls <= 2:
                    return RunResult(
                        {"status": "changes_requested", "summary": f"fix {audit_calls}", "blocking_issues": [f"issue {audit_calls}"], "non_blocking_notes": [], "question": ""},
                        "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                    )
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg_iso, store, notifier, runner=_IsoRunner(), registry=ProcessRegistry())
    wt = tmp_path / "iso" / "wt-iso"
    wt.mkdir(parents=True)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "iso/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/iso", "base1")),
        patch(
            "devflow.pipeline.commit_worktree_changes",
            # Note: conflict rounds 4, 5, 6 keep SAME net diff hash ("hash3") while advancing head_sha -> MUST NOT trip abort_on_identical_diff!
            side_effect=[
                ("head1", "diff1", "hash1"),
                ("head2", "diff2", "hash2"),
                ("head3", "diff3", "hash3"),
                ("head4", "diff3", "hash3"),
                ("head5", "diff3", "hash3"),
                ("head6", "diff3", "hash3"),
            ],
        ),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(88, "https://example/88")),
        patch(
            "devflow.pipeline.rebase_worktree_onto_default",
            side_effect=[
                MergeConflictError("与最新 `main` 存在合并冲突：UU hot.go"),
                MergeConflictError("与最新 `main` 存在合并冲突：UU hot.go (2)"),
                MergeConflictError("与最新 `main` 存在合并冲突：UU hot.go (3)"),
                (False, "head6", "base6"),
            ],
        ),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged88"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("iso-1", "rayctl fix iso"))
        orch.handle_incoming(_msg("iso-2", "go", root_id="iso-1"))
        paused = store.find_by_thread_or_root(thread_id=None, root_id="iso-1", parent_id=None)
        assert paused is not None
        # 2 audit reworks hit max_rework=2, then 2 conflict reworks succeeded, 3rd hit max_conflict_rework=2 -> paused!
        assert paused.status == "NEEDS_USER"
        assert paused.paused_stage == "DEVELOPING"
        assert paused.rework_count == 2
        assert paused.conflict_rework_count == 2
        assert "合并冲突已达上限（2 轮）" in (paused.last_question or "")

        # Replying `retry` grants 1 fresh conflict rework pass without altering rework_count!
        orch.handle_incoming(_msg("iso-3", "retry", root_id="iso-1"))
        done = store.get_task(paused.id)
        assert done is not None
        assert done.status == "DONE"
        assert done.rework_count == 2
        assert done.conflict_rework_count == 1  # rolled back to max_conflict_rework - 1 on resume and merged cleanly


def test_project_max_dev_concurrency_serial_queue_slot_hold_and_boot_recovery(tmp_path: Path):
    """AC4: max_dev_concurrency=1 queues 2nd approved/auto-proceed task without creating worktree;
    paused NEEDS_USER (429 or boot recovery) holds dev slot without letting 2nd task jump ahead;
    retry resumes in place; merge or cancel drains queue based on latest origin/main; idle boot recovery drains."""
    from dataclasses import replace

    base_cfg = _make_cfg(tmp_path / "conc")
    proj_serial = replace(base_cfg.projects["rayctl"], max_dev_concurrency=1)
    cfg = replace(base_cfg, projects={"rayctl": proj_serial})
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    t1_in_dev = threading.Event()
    t1_release_dev = threading.Event()
    wt_created_order: list[str] = []
    hit_429_once = {"flag": True}

    class _SerialRunner:
        def run_structured(self, *, task_id, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                if task_id == t1_id and hit_429_once["flag"]:
                    t1_in_dev.set()
                    t1_release_dev.wait(timeout=5)
                    hit_429_once["flag"] = False
                    raise ModelRateLimitError("HTTP 429 rate_limit_exceeded", had_progress=False)
                return RunResult(
                    {"status": "ok", "summary": f"done-{task_id}", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=_SerialRunner(), registry=ProcessRegistry())

    def _fake_create_wt(_cfg, _proj, task_id, _slug):
        wt_created_order.append(task_id)
        p = tmp_path / "conc" / f"wt-{task_id}"
        p.mkdir(parents=True, exist_ok=True)
        return p, f"devflow/{task_id}", f"base-for-{task_id}"

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "conc/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", side_effect=_fake_create_wt),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", side_effect=[(1, "https://example/1"), (2, "https://example/2"), (3, "https://example/3")]),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head1", "base1")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", side_effect=["merged-1", "merged-2", "merged-3"]),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("c-p1", "rayctl feature 1"))
        orch.handle_incoming(_msg("c-p2", "rayctl feature 2"))
        t1 = store.find_by_thread_or_root(thread_id=None, root_id="c-p1", parent_id=None)
        t2 = store.find_by_thread_or_root(thread_id=None, root_id="c-p2", parent_id=None)
        assert t1 is not None and t2 is not None
        t1_id = t1.id

        # Start task 1 in background thread -> blocks in dev-r1
        th1 = threading.Thread(target=orch.handle_incoming, args=(_msg("c-g1", "go", root_id="c-p1"),))
        th1.start()
        assert t1_in_dev.wait(timeout=5)
        assert wt_created_order == [t1.id]

        # Approve task 2 while task 1 holds the only dev slot -> task 2 MUST enter QUEUED(DEVELOPING) with NO worktree!
        orch.handle_incoming(_msg("c-g2", "go", root_id="c-p2"))
        t2_q = store.get_task(t2.id)
        assert t2_q is not None
        assert t2_q.status == "QUEUED"
        assert t2_q.paused_stage == "DEVELOPING"
        assert t2_q.is_dev_queued is True
        assert t2_q.worktree_path is None
        assert wt_created_order == [t1.id]
        # Plan queue claimer MUST NOT hijack dev-queued task
        assert store.claim_queued_task(t2.id) is None

        # Verify Feishu reply, status brief, and GitHub Issue comment wording for dev queue
        orch.handle_incoming(_msg("c-q2-reply", "还在吗", root_id="c-p2"))
        assert any("开发并发槽位" in m["text"] for m in notifier.posts)
        assert "排队等待项目开发槽位" in orch._format_task_brief(t2_q)
        issue_comment = format_issue_lifecycle_comment(cfg, proj_serial, t2_q, "dev_queued", detail="占用 1/1")
        assert "项目开发排队队列" in issue_comment

        # Release task 1 -> hits 429 and pauses to NEEDS_USER(DEVELOPING)
        t1_release_dev.set()
        th1.join(timeout=5)
        t1_paused = store.get_task(t1.id)
        assert t1_paused is not None
        assert t1_paused.status == "NEEDS_USER"
        assert t1_paused.paused_stage == "DEVELOPING"
        # Pause notification warns about holding dev slot
        assert any("占用项目" in m["text"] and "开发并发槽位" in m["text"] for m in notifier.posts)

        # Task 1 is paused at NEEDS_USER -> MUST keep dev slot; task 2 MUST NOT jump ahead!
        assert orch.drain_dev_queue("rayctl") == []
        assert orch.recover_queued_dev_tasks() == []
        t2_still_q = store.get_task(t2.id)
        assert t2_still_q is not None and t2_still_q.status == "QUEUED"
        assert wt_created_order == [t1.id]

        # Reply `retry` on task 1 -> resumes in place (NOT re-queued behind task 2), merges, and auto-launches task 2!
        orch.handle_incoming(_msg("c-r1", "retry", root_id="c-p1"))
        assert orch.wait_for_dev_queue(timeout=10)
        t1_done = store.get_task(t1.id)
        t2_done = store.get_task(t2.id)
        assert t1_done is not None and t1_done.status == "DONE"
        assert t2_done is not None and t2_done.status == "DONE"
        assert wt_created_order == [t1.id, t2.id]

        # Also test require_plan_approval=False + boot recovery protection + cancel release + idle boot recovery
        cfg_auto = replace(cfg, pipeline=replace(cfg.pipeline, require_plan_approval=False))
        orch_auto = Orchestrator(cfg_auto, store, notifier, runner=_SerialRunner(), registry=ProcessRegistry())

        # Seed an active DEVELOPING task (t3) and a dev-queued task (t4), then simulate reboot
        t3 = store.create_task(
            chat_id="c", root_message_id="boot-t3", thread_id="boot-t3",
            project_id="rayctl", request_text="rayctl active before crash", preset=None,
        )
        store.update_task(t3.id, status="DEVELOPING", plan_json='{"title":"t3"}', branch_name="devflow/t3", base_sha="b3")
        # Auto-approved plan for t4 while t3 is active -> enters QUEUED(DEVELOPING)
        orch_auto.handle_incoming(_msg("boot-t4", "rayctl auto approve queued"))
        t4 = store.find_by_thread_or_root(thread_id=None, root_id="boot-t4", parent_id=None)
        assert t4 is not None
        assert t4.status == "QUEUED" and t4.paused_stage == "DEVELOPING"
        assert t4.worktree_path is None

        # Simulate daemon reboot: recover_interrupted_on_boot converts t3 -> NEEDS_USER(DEVELOPING)
        recovered = store.recover_interrupted_on_boot()
        assert any(r.id == t3.id and r.status == "NEEDS_USER" and r.paused_stage == "DEVELOPING" for r in recovered)
        # recover_queued_dev_tasks MUST respect t3 holding the slot and NOT launch t4!
        assert orch_auto.recover_queued_dev_tasks() == []
        assert store.get_task(t4.id).status == "QUEUED"

        # Cancel t3 -> releases slot and auto-launches t4!
        orch_auto.cancel_task(t3.id, reason="operator cancel")
        assert orch_auto.wait_for_dev_queue(timeout=10)
        t4_done = store.get_task(t4.id)
        assert t4_done is not None and t4_done.status == "DONE"

    # Idle boot recovery: persisted QUEUED(DEVELOPING) with 0 occupied slots auto-starts on recover_queued_dev_tasks()
    cfg_idle = replace(cfg, projects={"rayctl": proj_serial})
    store_idle = TaskStore(tmp_path / "conc" / "idle.db")
    t_idle = store_idle.create_task(
        chat_id="c", root_message_id="idle-1", thread_id="idle-1",
        project_id="rayctl", request_text="rayctl idle recover", preset=None,
    )
    store_idle.update_task(
        t_idle.id,
        status="QUEUED",
        paused_stage="DEVELOPING",
        plan_json='{"title":"idle task","summary":"s","architecture_notes":"a","files_to_change":[],"implementation_steps":[],"acceptance_criteria":[],"risks":[],"question":"","project_id":"rayctl","status":"ok"}',
    )
    orch_idle = Orchestrator(cfg_idle, store_idle, FakeNotifier(cfg_idle.feishu), runner=_SerialRunner(), registry=ProcessRegistry())
    wt_idle = tmp_path / "conc" / "wt-idle"
    wt_idle.mkdir(parents=True, exist_ok=True)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "conc/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt_idle, "devflow/idle", "base-idle")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-i", "diff-i", "hash-i")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(12, "https://example/12")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head-i", "base-idle")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-idle"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        launched = orch_idle.recover_queued_dev_tasks()
        assert launched == [t_idle.id]
        assert orch_idle.wait_for_dev_queue(timeout=10)
    t_idle_done = store_idle.get_task(t_idle.id)
    assert t_idle_done is not None and t_idle_done.status == "DONE"


def test_releasing_push_failure_rolls_back_worktree_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression test: if push_worktree_branch fails after local merge+tests in RELEASING,
    worktree HEAD is rolled back to pre_sync_sha so retry passes verify_release_checkout,
    re-merges latest origin/main, pushes the updated SHA, and merges cleanly."""
    from dataclasses import replace

    base_cfg = _make_cfg(tmp_path / "push_retry")
    proj_serial = replace(base_cfg.projects["rayctl"], max_dev_concurrency=1)
    cfg = replace(base_cfg, projects={"rayctl": proj_serial})
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    # Real bare remote + local mirror
    bare = tmp_path / "push_retry" / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    mirror = cfg.repos_dir / "rayctl"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(mirror)], check=True)
    _git(mirror, "config", "user.name", "test")
    _git(mirror, "config", "user.email", "test@example.invalid")
    (mirror / "base.txt").write_text("base\n", encoding="utf-8")
    _git(mirror, "add", "base.txt")
    _git(mirror, "commit", "-qm", "init")
    _git(mirror, "branch", "-M", "main")
    _git(mirror, "push", "-qu", "origin", "main")
    base_main_sha = _git(mirror, "rev-parse", "origin/main")

    # Sanity check reset_worktree_head on non-git dir / unknown SHA
    non_git = tmp_path / "push_retry" / "not-a-repo"
    non_git.mkdir(parents=True)
    assert reset_worktree_head(cfg, non_git, base_main_sha) is False
    assert reset_worktree_head(cfg, mirror, "deadbeef" * 5) is False

    class _PushRetryRunner:
        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                return RunResult(
                    {"status": "ok", "summary": "done", "changed_files": ["feat.txt"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            if stage.startswith("audit-"):
                return RunResult(
                    {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
                    "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
                )
            return RunResult(
                {"status": "ok", "release_note": "ok", "risk_check": "ok", "question": ""},
                "{}", 0.05, role_cfg.cli, role_cfg.model, role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=_PushRetryRunner(), registry=ProcessRegistry())
    monkeypatch.setattr("devflow.git_ops.ensure_clean_mirror", lambda _c, _p: mirror)
    monkeypatch.setattr("devflow.git_ops._git_auth_args", lambda: ["git"])

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=mirror):
        orch.handle_incoming(_msg("pr-1", "rayctl feature push retry"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="pr-1", parent_id=None)
    assert task is not None

    # Create real worktree at the exact path verified by verify_release_checkout
    branch = f"devflow/{task.id.lower()}-push-retry"
    wt = cfg.worktrees_dir / f"{task.id}-rayctl"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(mirror, "worktree", "add", "-q", "-b", branch, str(wt), "origin/main")
    _git(wt, "config", "user.name", "test")
    _git(wt, "config", "user.email", "test@example.invalid")
    (wt / "feat.txt").write_text("feature work\n", encoding="utf-8")
    _git(wt, "add", "feat.txt")
    _git(wt, "commit", "-qm", "feat commit")
    _git(wt, "push", "-qu", "origin", f"HEAD:refs/heads/{branch}")
    pre_sync_sha = _git(wt, "rev-parse", "HEAD")

    # Advance origin/main with a non-conflicting commit so RELEASING performs a local 3-way merge
    (mirror / "main_advance.txt").write_text("main update 1\n", encoding="utf-8")
    _git(mirror, "add", "main_advance.txt")
    _git(mirror, "commit", "-qm", "main advance 1")
    _git(mirror, "push", "-qu", "origin", "main")
    _git(mirror, "fetch", "origin", "main")
    advanced_main_sha = _git(mirror, "rev-parse", "origin/main")

    push_attempts = 0

    def _flaky_push(c, w, b):
        nonlocal push_attempts
        push_attempts += 1
        if push_attempts == 1:
            raise RuntimeError("HTTP 502 Bad Gateway while pushing branch")
        return real_push_worktree_branch(c, w, b)

    # Note: verify_release_checkout, rebase_worktree_onto_default, verify_and_clean_worktree,
    # and reset_worktree_head ALL run their real git implementations here!
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=mirror),
        patch("devflow.pipeline.create_worktree", return_value=(wt, branch, base_main_sha)),
        patch("devflow.pipeline.commit_worktree_changes", return_value=(pre_sync_sha, "diff", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(42, "https://example/42")),
        patch("devflow.pipeline.push_worktree_branch", side_effect=_flaky_push),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged42") as mock_merge,
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        # 1st attempt: local merge succeeds, tests pass, push fails -> rolls back wt HEAD to pre_sync_sha and pauses
        orch.handle_incoming(_msg("pr-2", "go", root_id="pr-1"))
        paused = store.get_task(task.id)
        assert paused is not None
        assert paused.status == "NEEDS_USER"
        assert paused.paused_stage == "RELEASING"
        assert paused.head_sha == pre_sync_sha
        assert push_attempts == 1
        assert _git(wt, "rev-parse", "HEAD") == pre_sync_sha
        assert _git(wt, "status", "--porcelain") == ""
        assert _git(bare, "rev-parse", f"refs/heads/{branch}") == pre_sync_sha
        assert "已回滚本地工作区至同步前提交" in (paused.last_question or "")
        mock_merge.assert_not_called()
        events = store.list_events(task.id, limit=50)
        assert any(e["kind"] == "sync_rollback" for e in events)

        # 2nd attempt via `retry`: passes real verify_release_checkout, re-merges, pushes, and merges locked SHA!
        orch.handle_incoming(_msg("pr-3", "retry", root_id="pr-1"))
        done = store.get_task(task.id)
        assert done is not None
        assert done.status == "DONE"
        assert push_attempts == 2
        final_head = _git(wt, "rev-parse", "HEAD")
        assert final_head != pre_sync_sha
        assert done.merged_sha == "merged42"
        assert done.base_sha == advanced_main_sha
        assert _git(bare, "rev-parse", f"refs/heads/{branch}") == final_head
        assert (wt / "main_advance.txt").read_text(encoding="utf-8") == "main update 1\n"
        assert (wt / "feat.txt").read_text(encoding="utf-8") == "feature work\n"
        mock_merge.assert_called_once_with(cfg, proj_serial, 42, final_head)
