from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
from unittest.mock import patch

import pytest

from devflow.config import ProjectConfig
from devflow.deploy import run_post_deploy_checks, run_post_merge_deploy
from devflow.git_ops import TestReport
from devflow.pipeline import Orchestrator
from devflow.runners import ProcessRegistry
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _make_cfg, _msg, _ok_plan


def test_done_task_reopens_in_same_thread_and_ignores_trivial_acks(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = ScriptedRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "approved", "summary": "LGTM", "blocking_issues": [], "non_blocking_notes": [], "question": ""},
        {"status": "ok", "release_note": "v1", "risk_check": "ok", "question": ""},
        # Follow-up plan after reopening in same thread
        {**_ok_plan(), "title": "Follow-up UI fix"},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt1"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/t1", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(11, "https://github.com/x/y/pull/11")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged1"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("r1", "rayctl initial feature"))
        orch.handle_incoming(_msg("r2", "go", root_id="r1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="r1", parent_id=None)
        assert task is not None and task.status == "DONE"
        assert task.dev_round == 1

        # Trivial ack in DONE thread must NOT reopen
        before_calls = len(runner.calls)
        orch.handle_incoming(_msg("r3", "谢谢", root_id="r1", mentioned=False))
        assert len(runner.calls) == before_calls
        assert store.get_task(task.id).status == "DONE"

        # Real bug feedback in same DONE thread MUST reopen seamlessly!
        orch.handle_incoming(_msg("r4", "看板这里加载失败了，修一下", root_id="r1", mentioned=False))
        reopened = store.get_task(task.id)
        assert reopened is not None
        assert reopened.status == "AWAITING_GO"
        assert reopened.pr_number is None and reopened.pr_url is None and reopened.worktree_path is None
        assert reopened.rework_count == 0
        assert reopened.dev_round == 1  # Monotonic total rounds preserved!
        assert any("看板这里加载失败了" in n["text"] and "pull/11" in n["text"] for n in reopened.user_notes)
        assert reopened.plan["title"] == "Follow-up UI fix"


def test_post_deploy_health_checks_http_and_command(tmp_path: Path):
    payload_box = {"body": {"items": [1, 2], "total": 2}, "status": 200}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            raw = json.dumps(payload_box["body"]).encode("utf-8")
            self.send_response(payload_box["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = _make_cfg(tmp_path)
        proj = ProjectConfig(
            id="demo",
            label="Demo",
            aliases=("demo",),
            repository="owner/demo",
            default_branch="main",
            stack="Python",
            description="",
            test_commands=(),
            deploy={
                "type": "none",
                "health_checks": [
                    {"url": f"http://127.0.0.1:{port}/api/tasks?paged=1", "expect_status": 200, "expect_json_keys": ["items", "total"], "retries": 1},
                    {"cmd": [sys.executable, "-c", "print('ok')"], "retries": 1},
                ],
            },
        )
        summary = run_post_merge_deploy(cfg, proj, tmp_path, "abcdef123456")
        assert "上线实测验收通过" in summary

        # Simulate half-reloaded backend returning old list [] instead of {items, total}
        payload_box["body"] = [{"id": "old-shape"}]
        with pytest.raises(RuntimeError, match="expected JSON object"):
            run_post_deploy_checks(cfg, proj, tmp_path, "abcdef123456")
    finally:
        server.shutdown()
        server.server_close()


def test_schedule_idle_reload_never_restarts_while_tasks_are_active(tmp_path: Path, monkeypatch):
    import subprocess
    import yaml
    from devflow.deploy import schedule_idle_reload

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "data_dir": str(tmp_path),
            "feishu": {"chat_id": "c1", "owner_open_id": "o1", "bots": {}},
            "roles": {
                "supervisor": {"cli": "agy", "model": "m", "effort": "low"},
                "dev": {"cli": "codex", "model": "m", "effort": "low"},
                "audit": {"cli": "codex", "model": "m", "effort": "low"},
                "release": {"cli": "codex", "model": "m", "effort": "low"},
            },
            "projects": {
                "demo": {"label": "Demo", "repository": "owner/demo", "default_branch": "main"},
            },
        }),
        encoding="utf-8",
    )
    cfg = _make_cfg(tmp_path)
    cfg = cfg.__class__(**{**cfg.__dict__, "config_path": cfg_file})
    store = TaskStore(cfg.db_path)
    task = store.create_task(chat_id="c1", root_message_id="m1", thread_id="t1", project_id="demo", request_text="busy", preset="fast")
    store.update_task(task.id, status="DEVELOPING")

    marker = tmp_path / "reloaded.flag"
    proj = ProjectConfig(
        id="demo",
        label="Demo",
        aliases=("demo",),
        repository="owner/demo",
        default_branch="main",
        stack="Python",
        description="",
        test_commands=(),
        deploy={
            "type": "command",
            "reload_delay_sec": 0,
            "reload_max_wait_sec": 0,
            "reload_when_idle_cmd": [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ok')"],
        },
    )

    spawned: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def _capture_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr("devflow.deploy.subprocess.Popen", _capture_popen)

    # 1. With an active DEVELOPING task, timeout must skip reload rather than force-killing the daemon
    assert schedule_idle_reload(cfg, proj, task_id="T1", root_message_id="m1", merged_sha="abcdef123456")
    assert spawned[-1].wait(timeout=15) == 0
    assert not marker.exists()

    # 2. Once no active tasks remain, idle reload executes normally
    store.update_task(task.id, status="DONE")
    assert schedule_idle_reload(cfg, proj, task_id="T1", root_message_id="m1", merged_sha="abcdef123456")
    assert spawned[-1].wait(timeout=15) == 0
    assert marker.read_text(encoding="utf-8") == "ok"
