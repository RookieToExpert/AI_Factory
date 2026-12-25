"""Offline tests for non-executable workflow guard and Bot read_only/workspace_write enforcement."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from devflow.config import RoleConfig, effective_access, is_access_conflict, load_config, required_access_for_role
from devflow.git_ops import TestReport
from devflow.pipeline import Orchestrator
from devflow.store import TaskStore
from devflow.workflows import workflow_execution_status
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan


@pytest.mark.parametrize("wf_id", ["readonly_audit", "quick_fix", "custom_unknown_wf"])
def test_non_executable_workflow_blocks_at_plan_and_delivery_without_mutations(tmp_path: Path, wf_id: str):
    cfg = _make_cfg(tmp_path)
    proj = replace(cfg.projects["rayctl"], default_workflow=wf_id)
    cfg = replace(cfg, projects={"rayctl": proj})
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    runner_calls: list[str] = []

    class _TrackingRunner(ScriptedRunner):
        def run_structured(self, *, stage, **kwargs):
            runner_calls.append(stage)
            return super().run_structured(stage=stage, **kwargs)

    orch = Orchestrator(cfg, store, notifier, runner=_TrackingRunner([_ok_plan()]))

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree") as m_wt,
        patch("devflow.pipeline.push_and_upsert_pr") as m_pr,
        patch("devflow.pipeline.merge_pr_locked") as m_merge,
    ):
        # 1. Locked task is blocked BEFORE calling supervisor model
        t_locked = store.create_task(
            chat_id="oc_test",
            root_message_id="r-wf-locked",
            thread_id="r-wf-locked",
            project_id="rayctl",
            request_text="fix something",
            preset=None,
            project_locked=True,
        )
        res_locked = orch.run_plan_stage(t_locked.id)
        assert res_locked.status == "NEEDS_USER"
        assert wf_id in (res_locked.last_question or "")
        assert "standard_delivery" in (res_locked.last_question or "")
        assert runner_calls == []
        assert any(ev["kind"] == "workflow_blocked" for ev in store.list_events(t_locked.id))

        # 2. Unlocked task is blocked right after supervisor returns pid, before AWAITING_GO / plan_json
        orch.handle_incoming(_msg("r-wf-unlocked", "rayctl fix something"))
        t_unlocked = store.find_by_thread_or_root(thread_id=None, root_id="r-wf-unlocked", parent_id=None)
        assert t_unlocked is not None
        assert t_unlocked.status == "NEEDS_USER"
        assert t_unlocked.plan_json is None
        assert any(ev["kind"] == "workflow_blocked" for ev in store.list_events(t_unlocked.id))

        # 3. Direct delivery entry is also blocked before create_worktree
        t_deliv = store.create_task(
            chat_id="oc_test",
            root_message_id="r-wf-deliv",
            thread_id="r-wf-deliv",
            project_id="rayctl",
            request_text="fix something",
            preset=None,
        )
        store.update_task(t_deliv.id, status="DEVELOPING", project_id="rayctl", plan_json=json.dumps(_ok_plan()))
        res_deliv = orch.run_delivery_stages(t_deliv.id)
        assert res_deliv.status == "NEEDS_USER"
        assert any(ev["kind"] == "workflow_blocked" for ev in store.list_events(t_deliv.id))

        assert m_wt.call_count == 0
        assert m_pr.call_count == 0
        assert m_merge.call_count == 0
        assert not any(s.startswith("dev") for s in runner_calls)


def test_dev_role_read_only_blocks_before_invoking_dev_runner(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    ro_dev = RoleConfig("dev", "codex", "gpt-6.2-astra", "medium", 60, mode="read_only")
    cfg = replace(cfg, roles={**cfg.roles, "dev": ro_dev})
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    dev_runner_called = [False]

    class _FailOnDevRunner:
        def run_structured(self, *, stage, **kwargs):
            if stage.startswith("dev"):
                dev_runner_called[0] = True
                raise AssertionError("dev runner must not be invoked when dev.mode == read_only")
            raise AssertionError(f"unexpected stage: {stage}")

    orch = Orchestrator(cfg, store, notifier, runner=_FailOnDevRunner())
    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-ro-dev",
        thread_id="r-ro-dev",
        project_id="rayctl",
        request_text="fix",
        preset=None,
    )
    wt = tmp_path / "wt-ro"
    wt.mkdir()
    store.update_task(
        t.id,
        status="DEVELOPING",
        project_id="rayctl",
        plan_json=json.dumps(_ok_plan()),
        worktree_path=str(wt),
        branch_name="devflow/ro",
        base_sha="base123",
    )

    res = orch.run_delivery_stages(t.id, start_stage="DEVELOPING")
    assert res.status == "NEEDS_USER"
    assert res.paused_stage == "DEVELOPING"
    assert "read_only" in (res.last_question or "")
    assert "workspace_write" in (res.last_question or "")
    assert dev_runner_called[0] is False
    assert any(ev["kind"] == "bot_access_blocked" for ev in store.list_events(t.id))


def test_release_role_read_only_warns_without_blocking_and_default_mode_is_workspace_write(tmp_path: Path):
    # Verify access helpers
    assert required_access_for_role("supervisor") == "read_only"
    assert effective_access("supervisor", "workspace_write") == "read_only"
    assert is_access_conflict("supervisor", "workspace_write") is False

    assert required_access_for_role("dev") == "workspace_write"
    assert effective_access("dev", "read_only") == "blocked"
    assert is_access_conflict("dev", "read_only") is True
    assert effective_access("dev", "workspace_write") == "workspace_write"
    assert is_access_conflict("dev", "workspace_write") is False

    assert required_access_for_role("release") == "workspace_write"
    assert effective_access("release", "read_only") == "workspace_write"
    assert is_access_conflict("release", "read_only") is False

    # Verify workflow status helper
    assert workflow_execution_status("standard_delivery") == "executable"
    assert workflow_execution_status("readonly_audit") == "restricted"
    assert workflow_execution_status("quick_fix") == "restricted"
    assert workflow_execution_status("unknown_id") == "unknown"

    # Verify default mode for release loaded from YAML without explicit mode is workspace_write
    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        f"""
data_dir: {tmp_path}
feishu:
  chat_id: oc_test
  owner_open_id: ou_owner
  bots:
    supervisor: {{ name: Sup, env_file: {tmp_path}/s.env }}
roles:
  supervisor: {{ cli: agy, model: m1, effort: high }}
  dev: {{ cli: codex, model: m2, effort: high }}
  audit: {{ cli: codex, model: m3, effort: high }}
  release: {{ cli: codex, model: m4, effort: low }}
projects:
  app:
    repository: owner/app
    test_commands: []
""",
        encoding="utf-8",
    )
    loaded = load_config(cfg_yaml)
    assert loaded.roles["dev"].mode == "workspace_write"
    assert loaded.roles["release"].mode == "workspace_write"
    assert loaded.roles["supervisor"].mode == "read_only"
    assert loaded.roles["audit"].mode == "read_only"

    # Verify release role with explicit mode="read_only" logs bot_mode_mismatch warning and still completes
    cfg = _make_cfg(tmp_path)
    ro_rel = RoleConfig("release", "codex", "gpt-6.1-terra", "low", 60, mode="read_only")
    cfg = replace(cfg, roles={**cfg.roles, "release": ro_rel})
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner(
        [{"status": "ok", "release_note": "ok", "risk_check": "ok", "acceptance_checks": ["pytest ok"], "question": ""}]
    )
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt-rel"
    wt.mkdir()
    t = store.create_task(
        chat_id="oc_test",
        root_message_id="r-ro-rel",
        thread_id="r-ro-rel",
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
        branch_name="devflow/rel",
        base_sha="base123",
        head_sha="head123",
        pr_number=5,
        pr_url="https://github.com/example/rayctl/pull/5",
    )
    with (
        patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head123", "base123")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="b" * 40),
        patch("devflow.pipeline.remove_worktree"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
    ):
        res = orch.run_delivery_stages(t.id, start_stage="RELEASING")
    assert res.status == "DONE"
    assert any(ev["kind"] == "bot_mode_mismatch" for ev in store.list_events(t.id))
