"""Offline tests for scheduler fault isolation and task-mode project_id/preset composition."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from devflow.feishu import IncomingMessage, Notifier
from devflow.pipeline import Orchestrator
from devflow.prompts import compose_task_request_text
from devflow.runners import ProcessRegistry
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, ScriptedRunner, _ok_plan
from tests.test_web_console import _DummyRunner, _write_temp_config


def test_tick_isolates_invalid_cron_and_run_now_errors(tmp_path: Path, caplog):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    store.upsert_schedule("bad-cron", "Bad Cron", "rayctl", "not a valid cron", "inspect", "check", enabled=True)
    store.upsert_schedule("boom-run", "Boom Run", "rayctl", "0 9 * * *", "inspect", "check", enabled=True)
    store.upsert_schedule("good-job", "Good Job", "rayctl", "0 9 * * *", "inspect", "check", enabled=True)

    runner = ScheduleRunner(orch)
    triggered: list[str] = []

    def _fake_run_now(sid: str):
        if sid == "boom-run":
            raise RuntimeError("boom during run_now")
        triggered.append(sid)
        return {"schedule_id": sid, "status": "started"}

    runner.run_now = _fake_run_now  # type: ignore[method-assign]

    dt = datetime(2026, 12, 25, 9, 0)
    with caplog.at_level("ERROR", logger="devflow.scheduler"):
        fired1 = runner.tick(now=dt)
        # Second tick in the same minute must NOT spam invalid cron error again
        err_count_after_first = len(caplog.records)
        fired2 = runner.tick(now=dt)

    assert fired1 == ["good-job"]
    assert triggered == ["good-job"]
    assert fired2 == []
    assert any("bad-cron" in rec.message for rec in caplog.records)
    assert any("boom-run" in rec.message for rec in caplog.records)
    # Invalid cron was deduplicated within the same minute (no extra error for bad-cron on second tick)
    bad_cron_logs = [rec for rec in caplog.records if "bad-cron" in rec.message]
    assert len(bad_cron_logs) == 1
    assert err_count_after_first >= 2


def test_tick_handles_list_schedules_failure_without_raising(tmp_path: Path, caplog):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    runner = ScheduleRunner(orch)

    def _broken_list():
        raise RuntimeError("sqlite busy")

    store.list_schedules = _broken_list  # type: ignore[method-assign]
    with caplog.at_level("ERROR", logger="devflow.scheduler"):
        fired = runner.tick(now=datetime(2026, 12, 25, 9, 0))
    assert fired == []
    assert any("list schedules" in rec.message.lower() for rec in caplog.records)


def test_execute_schedule_task_mode_composes_project_and_preset_and_rejects_unknown_project(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    scripted = ScriptedRunner([_ok_plan("rayctl")])
    orch = Orchestrator(cfg, store, notifier, runner=scripted, registry=ProcessRegistry())
    runner = ScheduleRunner(orch)

    # 1. Valid project_id + preset -> IncomingMessage text carries #preset and project prefix,
    #    and Orchestrator creates task with correct project_id & preset
    store.upsert_schedule(
        "sched-task-ok",
        "Nightly Fix",
        "rayctl",
        "0 9 * * *",
        "task",
        "检查并修复过期依赖",
        preset="heavy",
        enabled=True,
    )
    received: list[IncomingMessage] = []
    orig_handle = orch.handle_incoming

    def _spy_handle(msg: IncomingMessage):
        received.append(msg)
        return orig_handle(msg)

    orch.handle_incoming = _spy_handle  # type: ignore[method-assign]
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        res = runner.execute_schedule("sched-task-ok")

    assert res["status"] == "ok"
    assert len(received) == 1
    assert received[0].text == "#heavy 检查并修复过期依赖"
    assert received[0].project_id == "rayctl"
    assert received[0].project_locked is True
    task = store.get_task(res["task_id"])
    assert task is not None
    assert task.project_id == "rayctl"
    assert task.project_locked == 1
    assert task.preset == "heavy"

    # 2. Unknown project_id -> records failed schedule run and does not call handle_incoming
    store.upsert_schedule(
        "sched-task-bad-proj",
        "Missing Project",
        "nonexistent_proj",
        "0 9 * * *",
        "task",
        "执行巡检",
        preset="fast",
        enabled=True,
    )
    res_bad = runner.execute_schedule("sched-task-bad-proj")
    assert res_bad["status"] == "failed"
    assert "nonexistent_proj" in res_bad["summary"]
    runs = store.list_schedule_runs("sched-task-bad-proj")
    assert runs and runs[0]["status"] == "failed"
    assert len(received) == 1


def test_compose_task_request_text_matches_legacy_web_behavior(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    assert compose_task_request_text(cfg, "修复崩溃", project_id="rayctl", preset="fast") == "#fast rayctl: 修复崩溃"
    assert compose_task_request_text(cfg, "rayctl 修复崩溃", project_id="rayctl", preset="heavy") == "#heavy rayctl 修复崩溃"
    assert compose_task_request_text(cfg, "修复", project_id="rayctl", release_text="只合并") == "rayctl: 修复\n发布：只合并"
    assert compose_task_request_text(cfg, "修复", project_id="rayctl", release_text="Release: merge_only") == "rayctl: 修复\nRelease: merge_only"
    assert compose_task_request_text(cfg, "修复", project_id="rayctl", release_text="line1\nline2") == "rayctl: 修复\n\n## 发布\nline1\nline2"
