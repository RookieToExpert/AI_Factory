from __future__ import annotations

from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from devflow.git_ops import TestReport, snapshot_worktree_head, verify_and_clean_worktree
from devflow.pipeline import Orchestrator
from devflow.prompts import RELEASE_SCHEMA, build_audit_prompt, build_release_prompt
from devflow.runners import ProcessRegistry, RunResult, detect_host_capabilities, format_host_capabilities
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan


class _RecordingRunner(ScriptedRunner):
    def run_structured(self, **kwargs):
        res = super().run_structured(**kwargs)
        self.calls[-1]["cwd"] = kwargs["cwd"]
        self.calls[-1]["read_only"] = kwargs.get("read_only", False)
        self.calls[-1]["prompt"] = kwargs["prompt"]
        return res


def test_release_and_audit_prompts_enforce_generic_acceptance_and_anti_regression(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    proj = cfg.projects["rayctl"]

    assert "changes_requested" in RELEASE_SCHEMA["properties"]["status"]["enum"]
    for field in ("project_kind", "acceptance_checks", "blocking_issues"):
        assert field in RELEASE_SCHEMA["required"]

    rel_prompt = build_release_prompt(
        project=proj,
        plan=_ok_plan(),
        audit_result={"status": "approved", "summary": "LGTM"},
        head_sha="deadbeef1234",
        pr_url="https://github.com/x/y/pull/42",
        test_passed=True,
        diff_text="diff --git a/a.go b/a.go\n+func ok() {}\n",
        host_capabilities="- 宿主机系统：Darwin (arm64)\n- 可用工具：go, node, curl\n- 可用无头浏览器：/usr/bin/chromium",
        worktree_path="/tmp/wt-42",
    )
    assert "通用自适应实测验收协议" in rel_prompt
    assert "Web / 前端" in rel_prompt
    assert "CLI / 命令行工具" in rel_prompt
    assert "/usr/bin/chromium" in rel_prompt
    assert "/tmp/wt-42" in rel_prompt
    assert "changes_requested" in rel_prompt
    assert "严禁依赖具体项目硬编码规则" in rel_prompt

    audit_prompt = build_audit_prompt(
        project=proj,
        plan=_ok_plan(),
        dev_result={"status": "ok", "summary": "done"},
        diff_text="diff --git a/a.go b/a.go\n+func ok() {}\n",
        test_report="PASS",
        attempt=2,
    )
    assert "Reward Hacking" in audit_prompt
    assert "不受收敛纪律豁免" in audit_prompt


def test_detect_host_capabilities_reports_headless_browsers(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(
        "devflow.runners.shutil.which",
        lambda name, path=None: f"/usr/bin/{name}" if name in {"git", "curl", "chromium"} else None,
    )
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    caps = detect_host_capabilities(cfg)
    assert "curl" in caps["available"]
    assert caps["browsers"] == ["/usr/bin/chromium"]
    formatted = format_host_capabilities(caps)
    assert "可用无头浏览器：/usr/bin/chromium" in formatted


def test_release_acceptance_runs_in_worktree_and_bounces_changes_requested_back_to_dev(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        _ok_plan(),
        # Round 1: dev ok -> audit approved -> release live acceptance finds UI/CLI bug!
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM r1", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {
            "status": "changes_requested",
            "project_kind": "cli_tool",
            "acceptance_checks": ["构建到 /tmp 并执行 `rayctl status` 返回非零退出码 2"],
            "blocking_issues": ["实测 `rayctl status` 报 nil pointer dereference"],
            "release_note": "",
            "risk_check": "CLI 主命令实测崩溃",
            "question": "",
        },
        # Round 2: dev fixes -> audit approves -> release live acceptance passes!
        {"status": "ok", "summary": "r2 fixed cli crash", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM r2", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {
            "status": "ok",
            "project_kind": "cli_tool",
            "acceptance_checks": ["构建到 /tmp 并执行 `rayctl status` 退出码 0，输出节点列表正常"],
            "blocking_issues": [],
            "release_note": "修复 rayctl status 空指针并实测通过",
            "risk_check": "低风险",
            "question": "",
        },
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-acc"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t-acc", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("head1", "diff1", "hash1"), ("head2", "diff2", "hash2")]),
        patch("devflow.pipeline.get_diff_between", return_value="inc diff"),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(21, "https://github.com/x/y/pull/21")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head1", "base1")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged2") as mock_merge,
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("acc1", "rayctl fix status"))
        orch.handle_incoming(_msg("acc2", "go", root_id="acc1"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="acc1", parent_id=None)
    assert task is not None
    assert task.status == "DONE"
    assert task.rework_count == 1
    assert task.dev_round == 2
    mock_merge.assert_called_once()

    release_calls = [c for c in runner.calls if c["stage"] == "release"]
    assert len(release_calls) == 2
    assert all(c["cwd"] == wt for c in release_calls)
    assert all(c["read_only"] is False for c in release_calls)

    # Round 2 dev prompt MUST receive Milo's real-world acceptance blocking issue
    dev_r2 = next(c for c in runner.calls if c["stage"] == "dev-r2")
    assert "nil pointer dereference" in dev_r2["prompt"]

    # Round 2 audit prompt MUST see Milo's rejection in previous review history
    audit_r2 = next(c for c in runner.calls if c["stage"] == "audit-r2")
    assert "nil pointer dereference" in audit_r2["prompt"]

    # Feishu notifications include both acceptance bounce and final acceptance checks
    assert any("发布前实测验收未通过" in p["text"] for p in notifier.posts)
    assert any("实测验收：构建到 /tmp 并执行 `rayctl status` 退出码 0" in p["text"] for p in notifier.posts)


@pytest.mark.parametrize("failure", ["empty_evidence", "wrong_head", "modified_source"])
def test_release_blocks_unverified_acceptance(tmp_path: Path, failure):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    class AcceptanceRunner(ScriptedRunner):
        def run_structured(self, **kwargs):
            if kwargs["stage"] == "release" and failure == "modified_source":
                (kwargs["cwd"] / "app.txt").write_text("edited during acceptance")
            return super().run_structured(**kwargs)

    runner = AcceptanceRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {
            "status": "ok",
            "project_kind": "web_app",
            "acceptance_checks": [] if failure == "empty_evidence" else ["completed"],
            "blocking_issues": [],
            "release_note": "看起来没问题",
            "risk_check": "ok",
            "question": "",
        },
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("ev1", "rayctl ui fix"))
    task = store.find_by_thread_or_root(thread_id=None, root_id="ev1", parent_id=None)
    wt = cfg.worktrees_dir / f"{task.id}-{task.project_id}"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
    (wt / "app.txt").write_text("original")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-qm", "initial"], cwd=wt, check=True)
    locked_sha = "0" * 40 if failure == "wrong_head" else snapshot_worktree_head(cfg, wt)

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t-ev", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=(locked_sha, "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(22, "https://github.com/x/y/pull/22")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head1", "base1")),
        patch("devflow.pipeline.merge_pr_locked") as mock_merge,
    ):
        orch.handle_incoming(_msg("ev2", "go", root_id="ev1"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="ev1", parent_id=None)
    assert task is not None
    assert task.status == "NEEDS_USER"
    assert task.paused_stage == "RELEASING"
    reason = {"empty_evidence": "acceptance_checks", "wrong_head": "待合并 SHA",
              "modified_source": "已跟踪文件变更"}[failure]
    assert reason in (task.last_question or "")
    assert any(call["stage"] == "release" for call in runner.calls) == (failure != "wrong_head")
    mock_merge.assert_not_called()


def test_release_acceptance_rejection_pauses_at_max_rework(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    reject_release = {
        "status": "changes_requested",
        "project_kind": "web_app",
        "acceptance_checks": ["Chrome headless 检查详情抽屉，标签栏高度为 0px"],
        "blocking_issues": ["详情抽屉标签栏不可见（height=0）"],
        "release_note": "",
        "risk_check": "前端核心导航不可用",
        "question": "",
    }
    runner = _RecordingRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        reject_release,
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-max-rw"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t-mrw", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(23, "https://github.com/x/y/pull/23")),
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head1", "base1")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked") as mock_merge,
    ):
        orch.handle_incoming(_msg("mrw1", "rayctl fix drawer"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="mrw1", parent_id=None)
        assert task is not None
        store.update_task(task.id, rework_count=cfg.pipeline.max_rework)
        orch.handle_incoming(_msg("mrw2", "go", root_id="mrw1"))

    task = store.get_task(task.id)
    assert task is not None
    assert task.status == "NEEDS_USER"
    assert task.paused_stage == "DEVELOPING"
    assert "最大返工上限" in (task.last_question or "")
    assert "height=0" in (task.last_question or "")
    mock_merge.assert_not_called()


def test_verify_and_clean_worktree_cleans_stray_files_and_blocks_head_mutation(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    head_before = snapshot_worktree_head(cfg, repo)
    assert head_before is not None

    # Simulate accidental dirty edits / stray artifacts during acceptance -> auto-cleaned
    (repo / "app.txt").write_text("dirty\n", encoding="utf-8")
    (repo / "stray.tmp").write_text("junk\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="已跟踪文件变更"):
        verify_and_clean_worktree(cfg, repo, head_before)
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True)
    with pytest.raises(RuntimeError, match="已跟踪文件变更"):
        verify_and_clean_worktree(cfg, repo, head_before)
    subprocess.run(["git", "restore", "--staged", "--worktree", "app.txt"], cwd=repo, check=True)
    dirty = verify_and_clean_worktree(cfg, repo, head_before)
    assert "stray.tmp" in dirty
    assert (repo / "app.txt").read_text(encoding="utf-8") == "v1\n"
    assert not (repo / "stray.tmp").exists()

    # Simulate unauthorized commit mutating HEAD -> MUST raise
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "unauthorized"], cwd=repo, check=True, capture_output=True)
    with pytest.raises(RuntimeError, match="待合并 SHA"):
        verify_and_clean_worktree(cfg, repo, head_before)
