from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import patch

import pytest

from devflow.config import AppConfig, FeishuConfig, PipelineConfig, ProjectConfig, ProxyConfig
from devflow.git_ops import TestReport, rebase_worktree_onto_default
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
    cfg = _make_cfg(tmp_path)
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
        assert task.rework_count == 1
        assert len(seen_dev_prompts) == 2
        assert "UU app.js" in seen_dev_prompts[1]
        assert "专门解决合并冲突" in seen_dev_prompts[1]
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

    def make_fake_run(rebase_stderr: str, status_stdout: str):
        def fake_run(cmd, *, cwd, env, timeout=120, check=True):
            if cmd[:2] == ["git", "rev-parse"] and cmd[2] == "origin/main":
                return subprocess.CompletedProcess(cmd, 0, "aaa111\n", "")
            if cmd[:2] == ["git", "rev-parse"] and cmd[2] == "HEAD":
                return subprocess.CompletedProcess(cmd, 0, "bbb222\n", "")
            if "merge-base" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            if "rebase" in cmd and "--abort" not in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", rebase_stderr)
            if cmd[:3] == ["git", "status", "--short"]:
                return subprocess.CompletedProcess(cmd, 0, status_stdout, "")
            if "--abort" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected git cmd: {cmd}")
        return fake_run

    # 1. Non-conflict failure (e.g. missing git committer identity)
    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("Committer identity unknown\n*** Please tell me who you are.", ""),
    )
    with pytest.raises(RuntimeError) as exc_info:
        rebase_worktree_onto_default(cfg, proj, wt, "feat/id")
    msg = str(exc_info.value)
    assert "rebase 失败" in msg
    assert "存在合并冲突" not in msg
    assert "Committer identity unknown" in msg

    # 2. Conflict reported via stderr CONFLICT even if status is empty
    monkeypatch.setattr(
        "devflow.git_ops._run",
        make_fake_run("CONFLICT (content): Merge conflict in app.py", ""),
    )
    with pytest.raises(RuntimeError) as exc_info2:
        rebase_worktree_onto_default(cfg, proj, wt, "feat/conflict")
    msg2 = str(exc_info2.value)
    assert "存在合并冲突" in msg2
    assert "CONFLICT (content)" in msg2


def test_rebase_conflict_persists_across_429_pause_and_resume_cold_and_warm(tmp_path: Path):
    """AUDITING(approved) -> RELEASING(rebase_conflict) -> dev-r2 429 pause -> resume (cold & warm)."""
    for use_warm_session in (False, True):
        sub_dir = tmp_path / ("warm" if use_warm_session else "cold")
        sub_dir.mkdir()
        cfg = _make_cfg(sub_dir)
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
            assert paused.last_review["source"] == "rebase_conflict"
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
    cfg = _make_cfg(tmp_path)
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
        assert paused.last_review["source"] == "rebase_test_failed"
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
