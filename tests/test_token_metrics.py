"""Offline tests for zero-overhead TokenUsage parsing, idempotent storage/backfill, Prompt purity, and APIs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from devflow.codex_app_server import _TurnTracker
from devflow.feishu import IncomingMessage, Notifier
from devflow.pipeline import Orchestrator
from devflow.prompts import build_audit_prompt, build_dev_prompt, build_release_prompt
from devflow.runners import (
    CLIRunner,
    CancelledError,
    ModelCapacityError,
    ProcessRegistry,
    RunResult,
    TokenUsage,
    parse_live_log_usage,
)
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore, canonical_stage
from devflow.web import _model_metrics, _tier_metrics, start_web_server
from tests.test_web_console import _DummyRunner, _http_json, _write_temp_config


def test_parse_codex_app_server_exact_resume_and_dedup(tmp_path: Path):
    """Complete `[TOK]` lines compute exact per-turn delta via `first_total - first_last` and ignore duplicates."""
    log_path = tmp_path / "120000-dev-r2-codex.live.log"
    # Resumed thread already had baseline total: in=10000, cached=6000, out=2000, reas=500.
    # Step 1 added last: in=4000, cached=2000, out=1000, reas=300 -> total: in=14000, cached=8000, out=3000, reas=800.
    # Duplicate notification of step 1 arrives.
    # Step 2 added last: in=5000, cached=4000, out=1500, reas=400 -> total: in=19000, cached=12000, out=4500, reas=1200.
    tok1 = {
        "total": {
            "totalTokens": 17000,
            "inputTokens": 14000,
            "cachedInputTokens": 8000,
            "outputTokens": 3000,
            "reasoningOutputTokens": 800,
        },
        "last": {
            "totalTokens": 5000,
            "inputTokens": 4000,
            "cachedInputTokens": 2000,
            "outputTokens": 1000,
            "reasoningOutputTokens": 300,
        },
        "modelContextWindow": 258400,
    }
    tok2 = {
        "total": {
            "totalTokens": 23500,
            "inputTokens": 19000,
            "cachedInputTokens": 12000,
            "outputTokens": 4500,
            "reasoningOutputTokens": 1200,
        },
        "last": {
            "totalTokens": 6500,
            "inputTokens": 5000,
            "cachedInputTokens": 4000,
            "outputTokens": 1500,
            "reasoningOutputTokens": 400,
        },
        "modelContextWindow": 258400,
    }
    log_path.write_text(
        "[12:00:01 SYS] app-server thread=thr_resume_1 model=gpt-6.2-astra effort=high sandbox=danger-full-access\n"
        f"[12:00:05 TOK] {json.dumps(tok1)}\n"
        f"[12:00:06 TOK] {json.dumps(tok1)}\n"
        f"[12:00:10 TOK] {json.dumps(tok2)}\n"
        f"[12:00:11 TOK] {json.dumps(tok2)}\n",
        encoding="utf-8",
    )
    baselines: dict[str, dict[str, int]] = {}
    usage, source = parse_live_log_usage(log_path, "codex", thread_baselines=baselines)
    assert source == "live"
    # Delta across step 1 + step 2: input=9000 (cached=6000, uncached=3000), output=2500, reasoning=700
    assert usage.input_tokens == 9000
    assert usage.cached_input_tokens == 6000
    assert usage.uncached_input_tokens == 3000
    assert usage.output_tokens == 2500
    assert usage.reasoning_tokens == 700
    assert usage.total_tokens == 11500
    assert usage.non_cached_tokens == 5500
    assert baselines["thr_resume_1"]["inputTokens"] == 19000


def test_codex_app_server_turn_tracker_writes_untruncated_tok(tmp_path: Path):
    """`_TurnTracker` no longer truncates `[TOK]` payloads at 300 characters."""
    live_log = tmp_path / "120000-dev-r1-codex.live.log"
    tracker = _TurnTracker("thr_full", live_log)
    try:
        big_usage = {
            "total": {
                "totalTokens": 123456789,
                "inputTokens": 100000000,
                "cachedInputTokens": 80000000,
                "cacheWriteInputTokens": 500000,
                "outputTokens": 23456789,
                "reasoningOutputTokens": 12000000,
            },
            "last": {
                "totalTokens": 123456789,
                "inputTokens": 100000000,
                "cachedInputTokens": 80000000,
                "cacheWriteInputTokens": 500000,
                "outputTokens": 23456789,
                "reasoningOutputTokens": 12000000,
            },
            "modelContextWindow": 258400,
            "extraPadding": "x" * 120,
        }
        tracker.handle_notification("thread/tokenUsage/updated", {"tokenUsage": big_usage})
    finally:
        tracker.close_log()

    raw = live_log.read_text(encoding="utf-8")
    assert len(raw) > 350
    usage, source = parse_live_log_usage(live_log, "codex")
    assert source == "live"
    assert usage.input_tokens == 100000000
    assert usage.cached_input_tokens == 80000000
    assert usage.cache_write_tokens == 500000
    assert usage.uncached_input_tokens == 19500000
    assert usage.output_tokens == 23456789
    assert usage.reasoning_tokens == 12000000


def test_parse_codex_app_server_legacy_truncated_backfill_estimated(tmp_path: Path):
    """Legacy 300-char truncated `[TOK]` lines fall back to per-thread total diffs marked `backfill_estimated`."""
    log1 = tmp_path / "120000-dev-r1-codex.live.log"
    log2 = tmp_path / "120500-dev-r2-codex.live.log"
    payload1 = json.dumps({
        "total": {"totalTokens": 15000, "inputTokens": 12000, "cachedInputTokens": 8000, "outputTokens": 3000, "reasoningOutputTokens": 1000},
        "last": {"totalTokens": 15000, "inputTokens": 12000, "cachedInputTokens": 8000, "outputTokens": 3000, "reasoningOutputTokens": 1000},
    })[:210]  # deliberately truncated mid-`last`
    payload2 = json.dumps({
        "total": {"totalTokens": 26000, "inputTokens": 21000, "cachedInputTokens": 15000, "outputTokens": 5000, "reasoningOutputTokens": 1800},
        "last": {"totalTokens": 11000, "inputTokens": 9000, "cachedInputTokens": 7000, "outputTokens": 2000, "reasoningOutputTokens": 800},
    })[:210]
    log1.write_text(
        "[12:00:01 SYS] app-server thread=thr_legacy model=gpt-6.2-astra effort=high sandbox=danger-full-access\n"
        f"[12:00:30 TOK] {payload1}\n",
        encoding="utf-8",
    )
    log2.write_text(
        "[12:05:01 SYS] app-server thread=thr_legacy model=gpt-6.2-astra effort=high sandbox=danger-full-access\n"
        f"[12:05:30 TOK] {payload2}\n",
        encoding="utf-8",
    )
    baselines: dict[str, dict[str, int]] = {}
    u1, s1 = parse_live_log_usage(log1, "codex", thread_baselines=baselines)
    u2, s2 = parse_live_log_usage(log2, "codex", thread_baselines=baselines)
    assert s1 == "backfill_estimated" and s2 == "backfill_estimated"
    assert u1.total_tokens == 15000 and u1.non_cached_tokens == 7000
    assert u2.input_tokens == 9000 and u2.cached_input_tokens == 7000 and u2.uncached_input_tokens == 2000
    assert u2.output_tokens == 2000 and u2.reasoning_tokens == 800
    assert u2.total_tokens == 11000 and u2.non_cached_tokens == 4000


def test_parse_codex_exec_dedup_and_warmup_filter(tmp_path: Path):
    """`codex exec` skips `log_only`, `error.message=`, `output_token_count=0`, and deduplicates identical trace_safe events."""
    log_path = tmp_path / "120000-audit-r1-codex.live.log"
    log_path.write_text(
        '[12:00:01 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:01Z" event.kind=response.completed input_token_count=2 output_token_count=0 cached_token_count=0\n'
        '[12:00:02 ERR] codex_otel.log_only: event.timestamp="2026-12-01T12:00:02Z" event.kind=response.completed input_token_count=10000 output_token_count=500 cached_token_count=6000\n'
        '[12:00:02 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:02Z" event.kind=response.completed input_token_count=10000 output_token_count=500 cached_token_count=6000 reasoning_token_count=150\n'
        '[12:00:02 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:02Z" event.kind=response.completed input_token_count=10000 output_token_count=500 cached_token_count=6000 reasoning_token_count=150\n'
        '[12:00:04 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:04Z" event.kind=response.completed input_token_count=5000 output_token_count=300 cached_token_count=3000 error.message=overloaded\n'
        '[12:00:06 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:06Z" event.kind=response.completed input_token_count=8000 output_token_count=400 cached_token_count=5000 reasoning_token_count=100\n',
        encoding="utf-8",
    )
    usage, source = parse_live_log_usage(log_path, "codex")
    assert source == "live"
    # Event 1: in=10000 (cached=6000, uncached=4000), out=500, reas=150
    # Event 2: in=8000 (cached=5000, uncached=3000), out=400, reas=100
    assert usage.input_tokens == 18000
    assert usage.cached_input_tokens == 11000
    assert usage.uncached_input_tokens == 7000
    assert usage.output_tokens == 900
    assert usage.reasoning_tokens == 250
    assert usage.total_tokens == 18900
    assert usage.non_cached_tokens == 7900


def test_parse_agy_and_claude_total_and_non_cached(tmp_path: Path):
    """`agy` and `claude` accurately report both `total_tokens` (including cache) and `non_cached_tokens`."""
    agy_log = tmp_path / "120000-plan-agy.live.log"
    agy_log.write_text(
        '[12:00:01 OUT] {"event": "init", "conversation_id": "conv-1"}\n'
        '[12:00:20 OUT] {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 109071, "output_tokens": 11614, "cache_read_tokens": 987227, "cache_write_tokens": 2000, "thinking_tokens": 3400, "total_tokens": 120685}}}\n',
        encoding="utf-8",
    )
    u_agy, s_agy = parse_live_log_usage(agy_log, "agy")
    assert s_agy == "live"
    assert u_agy.uncached_input_tokens == 109071
    assert u_agy.cached_input_tokens == 987227
    assert u_agy.cache_write_tokens == 2000
    assert u_agy.input_tokens == 109071 + 987227 + 2000
    assert u_agy.output_tokens == 11614
    assert u_agy.reasoning_tokens == 3400
    assert u_agy.total_tokens == u_agy.input_tokens + 11614
    assert u_agy.non_cached_tokens == 109071 + 2000 + 11614

    claude_log = tmp_path / "120100-plan-claude.live.log"
    claude_log.write_text(
        '[12:01:05 OUT] {"type": "result", "subtype": "success", "usage": {"input_tokens": 3000, "cache_creation_input_tokens": 4500, "cache_read_input_tokens": 40000, "output_tokens": 1200}}\n',
        encoding="utf-8",
    )
    u_cl, s_cl = parse_live_log_usage(claude_log, "claude")
    assert s_cl == "live"
    assert u_cl.uncached_input_tokens == 3000
    assert u_cl.cache_write_tokens == 4500
    assert u_cl.cached_input_tokens == 40000
    assert u_cl.input_tokens == 47500
    assert u_cl.output_tokens == 1200
    assert u_cl.total_tokens == 48700
    assert u_cl.non_cached_tokens == 3000 + 4500 + 1200


def test_realtime_record_plus_backfill_idempotent_and_error_path_recovery(tmp_path: Path):
    """Live recording in `_run_once` finally captures both success and timeout/cancel/capacity paths and never duplicates on backfill."""
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), registry=ProcessRegistry())
    task = store.create_task(
        chat_id="oc_test", root_message_id="om_live_1", thread_id="om_live_1",
        project_id="rayctl", request_text="live test", preset=None,
    )

    def fake_run_agy_ok(*, live_log: Path, **kwargs):
        live_log.write_text(
            '[12:00:05 OUT] {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 4000}}}\n',
            encoding="utf-8",
        )
        return "{}", {"status": "ok"}, "sess-1"

    def fake_run_codex_timeout(*, live_log: Path, **kwargs):
        live_log.write_text(
            '[12:00:09 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:09Z" event.kind=response.completed input_token_count=3000 output_token_count=200 cached_token_count=1000\n',
            encoding="utf-8",
        )
        raise TimeoutError("simulated timeout")

    def fake_run_codex_cancel(*, live_log: Path, **kwargs):
        live_log.write_text(
            '[12:00:10 ERR] codex_otel.trace_safe: event.timestamp="2026-12-01T12:00:10Z" event.kind=response.completed input_token_count=2000 output_token_count=100 cached_token_count=500\n',
            encoding="utf-8",
        )
        raise CancelledError("simulated cancel")

    with patch.object(orch.runner, "_run_agy", side_effect=fake_run_agy_ok):
        res = orch.runner.run_structured(
            task_id=task.id,
            stage="plan",
            role_cfg=cfg.roles["supervisor"],
            prompt="p",
            schema={"type": "object"},
            cwd=tmp_path,
        )
    assert res.usage.total_tokens == 5500
    assert res.usage.non_cached_tokens == 1500

    with patch.object(orch.runner, "_run_codex", side_effect=fake_run_codex_timeout):
        with pytest.raises(TimeoutError):
            orch.runner._run_once(
                task_id=task.id,
                stage="dev-r1",
                role_cfg=cfg.roles["dev"],
                prompt="p",
                schema={"type": "object"},
                cwd=tmp_path,
            )

    with patch.object(orch.runner, "_run_codex", side_effect=fake_run_codex_cancel):
        with pytest.raises(CancelledError):
            orch.runner._run_once(
                task_id=task.id,
                stage="dev-r1",
                role_cfg=cfg.roles["dev"],
                prompt="p",
                schema={"type": "object"},
                cwd=tmp_path,
            )

    before = store.get_task_token_usage(task.id)
    assert before["totals"]["calls"] == 3
    assert before["totals"]["total_tokens"] == 5500 + 3200 + 2100
    assert before["totals"]["non_cached_tokens"] == 1500 + 2200 + 1600
    statuses = {s["status"] for s in before["steps"]}
    assert statuses == {"ok", "timeout", "cancelled"}
    # Distinct log_file names even when two dev-r1 runs happen within the same second
    assert len({s["log_file"] for s in before["steps"]}) == 3

    # Running historical backfill MUST NOT double-count any live-recorded log_file!
    bf1 = store.backfill_token_usage_from_logs(cfg.logs_dir)
    assert bf1["inserted"] == 0 and bf1["already_done"] == 0
    bf2 = store.backfill_token_usage_from_logs(cfg.logs_dir)
    assert bf2["already_done"] == 1

    after = store.get_task_token_usage(task.id)
    assert after["totals"]["calls"] == 3
    assert after["totals"]["total_tokens"] == before["totals"]["total_tokens"]


def test_dummy_runner_compatibility_and_schedule_project_attribution(tmp_path: Path):
    """Test-double runners without `usage_recorder` stay untouched; `schedule-<id>` attributes `project_id` from schedules table."""
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)

    dummy = _DummyRunner()
    assert not hasattr(dummy, "usage_recorder")
    orch_dummy = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=dummy, registry=ProcessRegistry())
    assert not hasattr(orch_dummy.runner, "usage_recorder")

    # Schedule inspect attribution with real CLIRunner
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), registry=ProcessRegistry())
    sched = store.upsert_schedule(
        schedule_id="daily1",
        name="每日巡检",
        project_id="rayctl",
        cron_expr="0 9 * * *",
        mode="inspect",
        prompt="check",
    )

    def fake_run_agy_sched(*, live_log: Path, **kwargs):
        live_log.write_text(
            '[09:00:05 OUT] {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 800, "output_tokens": 200, "cache_read_tokens": 1000}}}\n',
            encoding="utf-8",
        )
        return "{}", {"summary": "all ok"}, "sess-sched"

    with patch.object(orch.runner, "_run_agy", side_effect=fake_run_agy_sched):
        orch.runner.run_structured(
            task_id=f"schedule-{sched['id']}",
            stage="inspect",
            role_cfg=cfg.roles["supervisor"],
            prompt="check",
            schema={"type": "object"},
            cwd=tmp_path,
        )

    analytics = store.query_token_analytics()
    assert analytics["summary"]["total_tokens"] == 2000
    assert analytics["by_project"][0]["project_id"] == "rayctl"
    assert analytics["by_stage"][0]["stage"] == "inspect"


def test_zero_extra_prompt_token_redline_across_triage_plan_review_and_downstream_prompts(tmp_path: Path):
    """Token data must NEVER leak into `task.plan_json` (including `_review`), `last_review_json`, or downstream dev/audit/release prompts."""
    cfg_path, cfg = _write_temp_config(tmp_path)
    # Enable triage + plan_review in config
    import yaml

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["pipeline"]["triage"] = True
    raw["pipeline"]["plan_review"] = True
    raw["roles"]["triage"] = dict(raw["roles"]["supervisor"])
    raw["roles"]["plan_reviewer"] = dict(raw["roles"]["audit"])
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    from devflow.config import load_config

    cfg = load_config(cfg_path)
    store = TaskStore(cfg.db_path)

    class _TokenAwareScriptedRunner:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def run_structured(self, *, task_id, stage, role_cfg, **kwargs):
            self.calls.append(stage)
            usage = TokenUsage(
                input_tokens=5000,
                uncached_input_tokens=1000,
                cached_input_tokens=4000,
                cache_write_tokens=0,
                output_tokens=500,
                reasoning_tokens=100,
                total_tokens=5500,
            )
            if stage == "triage":
                data = {"tier": "L", "reason": "complex feature", "risk_flags": []}
            elif stage == "plan":
                data = {
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": "Add filter",
                    "summary": "Initial plan",
                    "architecture_notes": "Clean design",
                    "files_to_change": ["main.go"],
                    "implementation_steps": ["edit main.go"],
                    "acceptance_criteria": ["tests pass"],
                    "risks": [],
                    "question": "",
                }
            elif stage == "plan-review":
                data = {
                    "status": "revise",
                    "summary": "Need one fix",
                    "issues": [{"severity": "major", "point": "edge case", "evidence": "main.go", "suggestion": "handle nil"}],
                }
            else:  # plan-revise
                data = {
                    "status": "ok",
                    "project_id": "rayctl",
                    "title": "Add filter",
                    "summary": "Revised plan",
                    "architecture_notes": "Clean design with nil check",
                    "files_to_change": ["main.go"],
                    "implementation_steps": ["edit main.go with nil check"],
                    "acceptance_criteria": ["tests pass"],
                    "risks": [],
                    "question": "",
                    "review_responses": ["[采纳] #1 handled nil"],
                }
            return RunResult(
                data=data,
                raw_output=json.dumps(data),
                duration_sec=1.2,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
                session_id="sid-1",
                usage=usage,
            )

    runner = _TokenAwareScriptedRunner()
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
        orch.handle_incoming(
            IncomingMessage("om_redline", "oc_test", None, None, "om_redline", "ou_test", "rayctl: add filter", True)
        )

    assert runner.calls == ["triage", "plan", "plan-review", "plan-revise"]
    task = store.list_tasks(10)[0]
    assert task.plan_json is not None
    stored_plan = json.loads(task.plan_json)
    assert "_review" in stored_plan

    forbidden_keys = ("total_tokens", "non_cached_tokens", "input_tokens", "cached_input_tokens", "output_tokens", "uncached_input_tokens", "cache_write_tokens", "reasoning_tokens")
    for fk in forbidden_keys:
        assert fk not in task.plan_json
        assert fk not in json.dumps(stored_plan["_review"], ensure_ascii=False)
    assert "tokens" not in stored_plan
    assert "tokens" not in stored_plan["_review"]

    # Events `_meta` SHOULD carry tokens
    events = store.list_events(task.id)
    meta_with_tokens = [
        ev for ev in events
        if ev.get("payload_json") and isinstance(json.loads(ev["payload_json"]).get("_meta", {}).get("tokens"), dict)
    ]
    assert len(meta_with_tokens) >= 3  # triaged, plan_review, plan_ready

    # Downstream prompts must NOT contain any token stat fields
    proj = cfg.projects["rayctl"]
    dev_prompt = build_dev_prompt(project=proj, plan=stored_plan, user_notes=[], attempt=1)
    audit_prompt = build_audit_prompt(
        project=proj,
        plan=stored_plan,
        dev_result={"status": "ok", "summary": "done", "changed_files": ["main.go"], "tests_run": "go test", "notes_for_reviewer": ""},
        diff_text="+// ok",
        test_report="PASS",
        attempt=1,
    )
    release_prompt = build_release_prompt(
        project=proj,
        plan=stored_plan,
        audit_result={"status": "approved", "summary": "lgtm", "blocking_issues": [], "non_blocking_notes": []},
        pr_url="https://github.com/RookieToExpert/rayctl/pull/1",
        head_sha="abc12345",
        test_passed=True,
    )
    for prompt_text in (dev_prompt, audit_prompt, release_prompt):
        for fk in forbidden_keys:
            assert fk not in prompt_text


def test_web_token_apis_batch_board_and_days_filtering(tmp_path: Path, monkeypatch):
    """Verify `/api/board`, `/api/tasks/<id>`, `/api/metrics/tokens?days=...`, and `/api/metrics/tiers`."""
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    t1 = store.create_task(chat_id="c", root_message_id="m_tok_1", thread_id=None, project_id="rayctl", request_text="feature A", preset=None)
    t2 = store.create_task(chat_id="c", root_message_id="m_tok_2", thread_id=None, project_id="rayctl", request_text="feature B", preset=None)
    store.update_task(t1.id, status="DONE", tier="L")
    store.update_task(t2.id, status="DONE", tier="S")

    now = datetime.now(timezone.utc)
    ts_recent = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_5d = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_20d = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_60d = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

    store.record_token_usage(
        task_id=t1.id, project_id="rayctl", stage="plan", step_label="plan",
        cli="agy", model="claude-opus-5-5-high", effort="high",
        uncached_input_tokens=10000, cached_input_tokens=90000, output_tokens=5000, reasoning_tokens=1500,
        duration_sec=20.0, log_file="100000-plan-agy.live.log", source="live", created_at=ts_recent,
    )
    store.record_token_usage(
        task_id=t1.id, project_id="rayctl", stage="dev-r1", step_label="dev-r1",
        cli="codex", model="gpt-6.2-astra", effort="high",
        uncached_input_tokens=20000, cached_input_tokens=80000, output_tokens=10000, reasoning_tokens=3000,
        duration_sec=45.0, log_file="100500-dev-r1-codex.live.log", source="backfill_estimated", created_at=ts_5d,
    )
    store.record_token_usage(
        task_id=t2.id, project_id="rayctl", stage="audit-r1", step_label="audit-r1",
        cli="codex", model="gpt-6.2-sol", effort="high",
        uncached_input_tokens=5000, cached_input_tokens=15000, output_tokens=2000,
        duration_sec=12.0, log_file="101000-audit-r1-codex.live.log", source="live", created_at=ts_20d,
    )
    store.record_token_usage(
        task_id=t2.id, project_id="rayctl", stage="release", step_label="release",
        cli="codex", model="gpt-6.1-terra", effort="low",
        uncached_input_tokens=3000, cached_input_tokens=7000, output_tokens=1000,
        duration_sec=8.0, log_file="101500-release-codex.live.log", source="live", created_at=ts_60d,
    )
    # Seed tier_outcome events
    store.log_event(t1.id, "DONE", "tier_outcome", "tier=L", {"tier": "L", "total_duration_sec": 65.0, "rework_count": 0, "escalated": False})
    store.log_event(t2.id, "DONE", "tier_outcome", "tier=S", {"tier": "S", "total_duration_sec": 20.0, "rework_count": 0, "escalated": False})

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        # Board must NOT invoke subprocess
        monkeypatch.setattr("devflow.web.subprocess.run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no subprocess")))
        code, board, _ = _http_json(f"{base}/api/board")
        assert code == 200
        by_id = {item["id"]: item for item in board["tasks"]}
        assert by_id[t1.id]["total_tokens"] == 215000
        assert by_id[t1.id]["non_cached_tokens"] == 45000
        assert by_id[t1.id]["token_summary"]["has_estimated"] is True
        assert by_id[t2.id]["total_tokens"] == 33000
        assert by_id[t2.id]["non_cached_tokens"] == 11000

        # Task detail returns complete token_usage
        code, detail, _ = _http_json(f"{base}/api/tasks/{t1.id}")
        assert code == 200
        tu = detail["token_usage"]
        assert tu["totals"]["total_tokens"] == 215000
        assert tu["totals"]["non_cached_tokens"] == 45000
        assert tu["has_estimated"] is True
        assert [s["stage"] for s in tu["by_stage"]] == ["plan", "dev"]
        assert len(tu["steps"]) == 2

        # /api/metrics/tokens?days=all|1|7|30
        code, m_all, _ = _http_json(f"{base}/api/metrics/tokens?days=all")
        assert code == 200
        assert m_all["summary"]["total_tokens"] == 248000
        assert m_all["summary"]["non_cached_tokens"] == 56000
        assert len(m_all["by_model"]) == 4
        assert len(m_all["by_stage"]) == 4
        assert len(m_all["by_project"]) == 1 and m_all["by_project"][0]["project_id"] == "rayctl"
        assert m_all["top_tasks"][0]["task_id"] == t1.id

        code, m_1, _ = _http_json(f"{base}/api/metrics/tokens?days=1")
        assert code == 200 and m_1["summary"]["total_tokens"] == 105000
        # Configured models with 0 calls in the 24h window are still present at the bottom
        assert len(m_1["by_model"]) == 4
        assert m_1["by_model"][-1]["total_tokens"] == 0

        code, m_7, _ = _http_json(f"{base}/api/metrics/tokens?days=7")
        assert code == 200 and m_7["summary"]["total_tokens"] == 215000

        code, m_30, _ = _http_json(f"{base}/api/metrics/tokens?days=30")
        assert code == 200 and m_30["summary"]["total_tokens"] == 237000

        code, _, _ = _http_json(f"{base}/api/metrics/tokens?days=999")
        assert code == 400

        # /api/metrics/tiers includes avg_tokens & avg_non_cached_tokens
        code, tiers, _ = _http_json(f"{base}/api/metrics/tiers")
        assert code == 200
        assert tiers["L"]["avg_tokens"] == 215000
        assert tiers["L"]["avg_non_cached_tokens"] == 45000
        assert tiers["S"]["avg_tokens"] == 33000
        assert tiers["S"]["avg_non_cached_tokens"] == 11000

        # Legacy _model_metrics keys remain compatible for export_static (with rate_limit_hits)
        legacy = _model_metrics(orch, cfg)
        assert set(legacy["gpt-6.2-astra"].keys()) == {
            "starts", "completions", "capacity_hits", "rate_limit_hits", "resumes", "failovers"
        }
    finally:
        handle.stop()


def test_canonical_stage_normalization():
    assert canonical_stage("triage") == "triage"
    assert canonical_stage("triage-fb1") == "triage"
    assert canonical_stage("plan") == "plan"
    assert canonical_stage("plan-revise") == "plan"
    assert canonical_stage("plan-review") == "plan_review"
    assert canonical_stage("plan-review-fb1") == "plan_review"
    assert canonical_stage("dev-r2-fb1-r3") == "dev"
    assert canonical_stage("audit-r1") == "audit"
    assert canonical_stage("release-comeback") == "release"
    assert canonical_stage("inspect") == "inspect"


def test_backfill_from_logs_handles_truncated_app_server_and_schedule(tmp_path: Path):
    """One-time historical backfill parses truncated app-server threads chronologically and maps schedule project_id."""
    import os

    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    task = store.create_task(
        chat_id="c", root_message_id="m_bf_1", thread_id=None,
        project_id="rayctl", request_text="hist task", preset=None,
    )
    store.upsert_schedule(
        schedule_id="nightly",
        name="夜间巡检",
        project_id="rayctl",
        cron_expr="0 2 * * *",
        mode="inspect",
        prompt="check",
    )

    tdir = cfg.logs_dir / task.id
    tdir.mkdir(parents=True, exist_ok=True)
    sdir = cfg.logs_dir / "schedule-nightly"
    sdir.mkdir(parents=True, exist_ok=True)

    p1 = json.dumps({
        "total": {"totalTokens": 10000, "inputTokens": 8000, "cachedInputTokens": 5000, "outputTokens": 2000, "reasoningOutputTokens": 500},
        "last": {"totalTokens": 10000, "inputTokens": 8000, "cachedInputTokens": 5000, "outputTokens": 2000, "reasoningOutputTokens": 500},
    })[:200]
    p2 = json.dumps({
        "total": {"totalTokens": 16000, "inputTokens": 13000, "cachedInputTokens": 9000, "outputTokens": 3000, "reasoningOutputTokens": 900},
        "last": {"totalTokens": 6000, "inputTokens": 5000, "cachedInputTokens": 4000, "outputTokens": 1000, "reasoningOutputTokens": 400},
    })[:200]

    f1 = tdir / "100000-dev-r1-codex.live.log"
    f2 = tdir / "100500-dev-r2-codex.live.log"
    f3 = sdir / "020000-inspect-agy.live.log"
    f1.write_text(
        "[10:00:01 SYS] app-server thread=thr_hist model=gpt-6.2-astra effort=high sandbox=danger-full-access\n"
        f"[10:00:10 TOK] {p1}\n",
        encoding="utf-8",
    )
    f2.write_text(
        "[10:05:01 SYS] app-server thread=thr_hist model=gpt-6.2-astra effort=high sandbox=danger-full-access\n"
        f"[10:05:10 TOK] {p2}\n",
        encoding="utf-8",
    )
    f3.write_text(
        '[02:00:05 OUT] {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 500, "output_tokens": 100, "cache_read_tokens": 1400}}}\n',
        encoding="utf-8",
    )
    os.utime(f1, (1700000100, 1700000100))
    os.utime(f2, (1700000200, 1700000200))
    os.utime(f3, (1700000300, 1700000300))

    res = store.backfill_token_usage_from_logs(cfg.logs_dir)
    assert res["inserted"] == 3
    assert res["estimated"] == 2
    assert res["already_done"] == 0

    tu = store.get_task_token_usage(task.id)
    assert tu["has_estimated"] is True
    assert tu["totals"]["total_tokens"] == 16000
    assert tu["totals"]["non_cached_tokens"] == 7000  # (8000-5000+2000) + (5000-4000+1000)
    assert [s["total_tokens"] for s in tu["steps"]] == [10000, 6000]
    assert all(s["source"] == "backfill_estimated" for s in tu["steps"])

    sched_tu = store.get_task_token_usage("schedule-nightly")
    assert sched_tu["totals"]["total_tokens"] == 2000
    assert sched_tu["steps"][0]["source"] == "backfill"

    # Re-running with force=True must still be idempotent (0 inserted due to INSERT OR IGNORE)
    res_again = store.backfill_token_usage_from_logs(cfg.logs_dir, force=True)
    assert res_again["inserted"] == 0
    assert store.get_task_token_usage(task.id)["totals"]["total_tokens"] == 16000


def test_release_design_canonical_stage_and_attribution(tmp_path: Path):
    """`release_design` must not collapse into `release`, and `reldesign--<pid>--<nonce>` attributes project accurately."""
    assert canonical_stage("release_design") == "release_design"
    assert canonical_stage("release-design") == "release_design"
    assert canonical_stage("release_design-r1") == "release_design"
    assert canonical_stage("release-design-fb1") == "release_design"
    assert canonical_stage("release") == "release"
    assert canonical_stage("release-r1") == "release"

    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    usage = TokenUsage(
        input_tokens=2000,
        uncached_input_tokens=800,
        cached_input_tokens=1200,
        output_tokens=300,
        total_tokens=2300,
    )
    orch._record_token_usage(
        task_id="reldesign--rayctl--ab12cd34",
        stage="release_design",
        step_label="release_design",
        cli="agy",
        model="gemini-4-neon-medium",
        effort="medium",
        usage=usage,
        duration_sec=0.8,
        status="ok",
        log_file="120000-release_design-agy.live.log",
    )
    analytics = store.query_token_analytics()
    assert [s["stage"] for s in analytics["by_stage"]] == ["release_design"]
    assert [p["project_id"] for p in analytics["by_project"]] == ["rayctl"]
    assert analytics["top_tasks"][0]["task_id"] == "reldesign--rayctl--ab12cd34"
    assert analytics["top_tasks"][0]["status"] == "RELEASE_DESIGN"
