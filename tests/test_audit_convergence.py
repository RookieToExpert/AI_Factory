from __future__ import annotations

from unittest.mock import patch

from devflow.pipeline import Orchestrator
from devflow.prompts import build_audit_prompt, build_plan_prompt, format_audit_diff
from devflow.runners import detect_host_capabilities, format_host_capabilities
from devflow.store import TaskStore

from devflow.git_ops import TestReport
from test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan


def _diff(path: str, size: int) -> str:
    return f"diff --git a/{path} b/{path}\n" + ("x" * size) + "\n"


def test_format_audit_diff_prioritizes_primary_files(tmp_path):
    diff = "".join(
        (
            _diff("a_generated.patch", 80_000),
            _diff("package-lock.json", 30_000),
            _diff("z_service.py", 2_000),
            _diff("z_handler.py", 2_000),
        )
    )
    rendered = format_audit_diff(diff, max_chars=20_000)
    assert len(rendered) <= 20_000
    assert "# Diff summary: 4 files (2 primary, 2 bulk/lock/patch)" in rendered
    assert "diff --git a/z_service.py b/z_service.py" in rendered
    assert "diff --git a/z_handler.py b/z_handler.py" in rendered
    assert "bulk/lock/patch file omitted from inline prompt" in rendered


def test_audit_prompt_includes_convergence_context(tmp_path):
    cfg = _make_cfg(tmp_path)
    project = cfg.projects["rayctl"]
    prompt = build_audit_prompt(
        project, _ok_plan(), {"summary": "r2"}, "diff --git a/x.go b/x.go\n+new", "ok", 2,
        previous_reviews=[{"status": "changes_requested", "summary": "修复空指针", "blocking_issues": ["空指针"]}],
        incremental_diff="diff --git a/x.go b/x.go\n+fix",
        host_capabilities="- 宿主机系统：Linux (x86_64)",
    )
    assert "历史审核记录" in prompt and "空指针" in prompt
    assert "本轮返工增量 Diff" in prompt and "fix" in prompt
    assert "当前宿主机环境能力" in prompt
    assert "收敛纪律" in prompt and "挤牙膏" in prompt


def test_host_capabilities_and_plan_injection(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr("devflow.runners.platform.system", lambda: "Linux")
    monkeypatch.setattr("devflow.runners.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("devflow.runners.shutil.which", lambda name, path=None: name in {"git", "python3"})
    caps = detect_host_capabilities(cfg)
    assert caps["available"] == ["git", "python3"]
    assert "docker" in caps["missing"]
    formatted = format_host_capabilities(caps)
    assert "Linux (x86_64)" in formatted and "git, python3" in formatted
    prompt = build_plan_prompt(cfg, "修复问题", "rayctl", [], host_capabilities=formatted)
    assert "当前宿主机环境能力" in prompt
    assert "宿主机可验证验收原则" in prompt


def test_previous_reviews_are_restored_from_sqlite(tmp_path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    task = store.create_task(chat_id="c", root_message_id="r", thread_id=None, project_id="rayctl", request_text="x", preset=None)
    store.log_event(task.id, "AUDITING", "changes_requested", "第一轮", {"status": "changes_requested", "summary": "第一轮", "blocking_issues": ["bug"]})
    store.log_event(task.id, "AUDITING", "approved", "第二轮", {"status": "approved", "summary": "第二轮", "blocking_issues": []})
    store.log_event(task.id, "AUDITING", "blocked", "坏 payload", "not-json")
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu))
    reviews = orch._collect_previous_reviews(task.id)
    assert reviews[0]["blocking_issues"] == ["bug"]
    assert reviews[1]["status"] == "approved"
    assert reviews[2] == {"status": "blocked", "summary": "坏 payload", "blocking_issues": []}


def test_two_round_pipeline_carries_review_memory_and_incremental_diff(tmp_path):
    cfg = _make_cfg(tmp_path)

    class PromptRunner(ScriptedRunner):
        def __init__(self, responses):
            super().__init__(responses)
            self.prompts = []

        def run_structured(self, **kwargs):
            self.prompts.append(kwargs["prompt"])
            return super().run_structured(**kwargs)

    runner = PromptRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["x.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "changes_requested", "summary": "修复空指针", "blocking_issues": ["处理 nil 输入"], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "summary": "r2", "changed_files": ["x.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "通过", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "release_note": "done", "risk_check": "ok", "question": ""},
    ])
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=runner)
    wt = tmp_path / "wt"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t", "base")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("h1", "d1", "hash1"), ("h2", "d2", "hash2")]),
        patch("devflow.pipeline.get_diff_between", return_value="diff --git a/x.go b/x.go\n+incremental"),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(1, "https://example.invalid/pr/1")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("r1", "rayctl fix"))
        orch.handle_incoming(_msg("r2", "go", root_id="r1"))

    audit_prompts = [p for p in runner.prompts if "独立代码审计工程师" in p]
    assert len(audit_prompts) == 2
    assert "处理 nil 输入" in audit_prompts[1]
    assert "incremental" in audit_prompts[1]
    assert "当前宿主机环境能力" in audit_prompts[1]
