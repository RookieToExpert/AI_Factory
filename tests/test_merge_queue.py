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
from devflow.runners import ProcessRegistry, RunResult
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
    with pytest.raises(RuntimeError) as exc_info:
        rebase_worktree_onto_default(cfg, proj, wt, "feat/conflict")
    msg2 = str(exc_info.value)
    assert "存在合并冲突" in msg2
    assert "CONFLICT (content)" in msg2
