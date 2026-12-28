"""Comprehensive offline unit tests for cross-task quota pool cooldown (circuit breaker)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
from unittest.mock import patch

import pytest
import yaml

from devflow.codex_app_server import classify_app_server_error
from devflow.config import (
    AppConfig,
    FeishuConfig,
    PipelineConfig,
    ProxyConfig,
    RoleConfig,
    load_config,
)
from devflow.feishu import Notifier
from devflow.pipeline import Orchestrator
from devflow.project_admin import reload_config_into
from devflow.runners import (
    CLIRunner,
    CancelledError,
    ModelCapacityError,
    ModelRateLimitError,
    POOL_COOLDOWNS_META_KEY,
    PoolCooldownTracker,
    ProcessRegistry,
    RunResult,
    parse_rate_limit_reset_time,
    sanitize_rate_limit_reason,
)
from devflow.store import TaskStore

TZ_PLUS8 = timezone(timedelta(hours=8))


def _make_cfg(tmp_path: Path, *, notify_mode: str = "concise", **pipeline_kwargs) -> AppConfig:
    return AppConfig(
        data_dir=tmp_path,
        env_path=f"{tmp_path}:/usr/bin:/bin",
        proxy=ProxyConfig(),
        feishu=FeishuConfig(chat_id="oc_test", owner_open_id="ou_owner", require_mention=True, bots={}, notify_mode=notify_mode),
        roles={
            "supervisor": RoleConfig("supervisor", "codex", "gpt-5.4", "high", 60, 30, 30),
            "dev": RoleConfig("dev", "codex", "gpt-5.4", "high", 60, 30, 30),
            "audit": RoleConfig("audit", "codex", "gpt-5.4", "high", 60, 30, 30),
            "release": RoleConfig("release", "codex", "gpt-5.4", "low", 60, 30, 30),
        },
        effort_presets={},
        pipeline=PipelineConfig(**pipeline_kwargs),
        projects={},
    )


class _FakeClock:
    def __init__(self, initial: datetime) -> None:
        self.now = initial

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


# ---------------------------------------------------------------------------
# 1. Reset time parsing, sanitization, and config loading
# ---------------------------------------------------------------------------


def test_parse_codex_absolute_time_same_day_and_next_day():
    # Local 14:00 (+08:00), message says 3:49 PM -> same day 15:49 + 60s = 15:50 (+08:00) = 07:50Z
    now_before = datetime(2026, 4, 15, 14, 0, 0, tzinfo=TZ_PLUS8)
    until_utc, parsed = parse_rate_limit_reset_time(
        "You've hit your usage limit. Upgrade to Pro or try again at 3:49 PM.",
        now=now_before,
        buffer_sec=60,
    )
    assert parsed is True
    assert until_utc == datetime(2026, 4, 15, 7, 50, 0, tzinfo=timezone.utc)

    # Local 16:00 (+08:00), 3:49 PM has passed -> rolls over to next day 15:50 (+08:00)
    now_after = datetime(2026, 4, 15, 16, 0, 0, tzinfo=TZ_PLUS8)
    until_next_utc, parsed2 = parse_rate_limit_reset_time(
        "You've hit your usage limit. try again at 3:49 PM.",
        now=now_after,
        buffer_sec=60,
    )
    assert parsed2 is True
    assert until_next_utc == datetime(2026, 4, 16, 7, 50, 0, tzinfo=timezone.utc)


def test_parse_agy_and_general_relative_durations():
    now = datetime(2026, 4, 15, 10, 0, 0, tzinfo=TZ_PLUS8)

    # AGY compact format `4h0m23s` (no word boundary between h/0 or m/2)
    until1, parsed1 = parse_rate_limit_reset_time(
        "RESOURCE_EXHAUSTED (code 429): Quota exceeded. Resets in 4h0m23s.",
        now=now,
        buffer_sec=60,
    )
    assert parsed1 is True
    assert until1 == (now + timedelta(hours=4, minutes=0, seconds=23 + 60)).astimezone(timezone.utc)

    # `try again in 15 minutes`
    until2, parsed2 = parse_rate_limit_reset_time(
        "429 Too Many Requests, please try again in 15 minutes.",
        now=now,
        buffer_sec=60,
    )
    assert parsed2 is True
    assert until2 == (now + timedelta(minutes=15, seconds=60)).astimezone(timezone.utc)

    # `in 2h 30m`
    until3, parsed3 = parse_rate_limit_reset_time(
        "Quota exhausted, available in 2h 30m",
        now=now,
        buffer_sec=60,
    )
    assert parsed3 is True
    assert until3 == (now + timedelta(hours=2, minutes=30, seconds=60)).astimezone(timezone.utc)


def test_parse_fallback_default_max_cap_and_log_path_stripping():
    now = datetime(2026, 4, 15, 10, 0, 0, tzinfo=TZ_PLUS8)

    # Unparseable falls back to default_sec
    until_def, parsed_def = parse_rate_limit_reset_time(
        "429 Too Many Requests。日志：`/Users/alice/dev/devflow/logs/DF-0415-001/123456-plan-codex.live.log`",
        now=now,
        default_sec=900,
        buffer_sec=60,
        max_sec=86400,
    )
    assert parsed_def is False
    assert until_def == (now + timedelta(seconds=900)).astimezone(timezone.utc)

    # Exceeding max_sec is clamped
    until_cap, parsed_cap = parse_rate_limit_reset_time(
        "Resets in 5d 2h",
        now=now,
        default_sec=900,
        buffer_sec=60,
        max_sec=86400,
    )
    assert parsed_cap is True
    assert until_cap == (now + timedelta(seconds=86400)).astimezone(timezone.utc)

    # Sanitized reason must strip local log paths
    clean = sanitize_rate_limit_reason(
        "codex 触发上游 429 限流（You've hit your usage limit. try again at 3:49 PM.）。日志：`/Users/secret/logs/DF-1/091200-dev-codex.live.log`"
    )
    assert "/Users/secret" not in clean
    assert ".live.log" not in clean
    assert "3:49 PM" in clean


def test_config_loads_pool_cooldown_defaults_and_overrides(tmp_path: Path):
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir()
    (bots_dir / "supervisor.env").write_text("FEISHU_APP_ID=a\nFEISHU_APP_SECRET=b\n", encoding="utf-8")
    cfg_path = tmp_path / "config.yaml"
    base = {
        "data_dir": str(tmp_path),
        "feishu": {"chat_id": "oc_1", "owner_open_id": "ou_1", "bots": {"supervisor": {"name": "sup", "env_file": str(bots_dir / "supervisor.env")}}},
        "roles": {"supervisor": {"cli": "codex", "model": "gpt-5.4", "effort": "high"}},
        "projects": {"demo": {"repository": "org/demo"}},
    }
    cfg_path.write_text(yaml.safe_dump(base), encoding="utf-8")
    cfg_default = load_config(cfg_path)
    assert cfg_default.pipeline.pool_cooldown_default_sec == 900
    assert cfg_default.pipeline.pool_cooldown_buffer_sec == 60
    assert cfg_default.pipeline.pool_cooldown_max_sec == 86400

    base["pipeline"] = {
        "pool_cooldown_default_sec": 1200,
        "pool_cooldown_buffer_sec": 30,
        "pool_cooldown_max_sec": 43200,
    }
    cfg_path.write_text(yaml.safe_dump(base), encoding="utf-8")
    cfg_custom = load_config(cfg_path)
    assert cfg_custom.pipeline.pool_cooldown_default_sec == 1200
    assert cfg_custom.pipeline.pool_cooldown_buffer_sec == 30
    assert cfg_custom.pipeline.pool_cooldown_max_sec == 43200

    # Invalid values fall back safely
    base["pipeline"] = {
        "pool_cooldown_default_sec": -5,
        "pool_cooldown_buffer_sec": -1,
        "pool_cooldown_max_sec": True,
    }
    cfg_path.write_text(yaml.safe_dump(base), encoding="utf-8")
    cfg_bad = load_config(cfg_path)
    assert cfg_bad.pipeline.pool_cooldown_default_sec == 900
    assert cfg_bad.pipeline.pool_cooldown_buffer_sec == 60
    assert cfg_bad.pipeline.pool_cooldown_max_sec == 86400


# ---------------------------------------------------------------------------
# 2. AGY 429 classification & anti-truncation & Capacity boundary
# ---------------------------------------------------------------------------


def test_agy_status_error_429_rc0_classified_as_rate_limit_not_capacity(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    fake_agy = tmp_path / "agy"
    err_payload = (
        "RESOURCE_EXHAUSTED (code 429): " + ("upstream detail " * 18)
        + "You have exhausted your quota for this model. Resets in 4h0m23s."
    )
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"print(json.dumps({{'event': 'result', 'result': {{'status': 'ERROR', 'error': {err_payload!r}}}}}), flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    role = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 30, 15, 30)
    with pytest.raises(ModelRateLimitError) as exc_info:
        runner._run_once(
            task_id="T-AGY-429-RC0",
            stage="plan",
            role_cfg=role,
            prompt="hello",
            schema={"type": "object"},
            cwd=tmp_path,
        )
    assert "Resets in 4h0m23s" in str(exc_info.value)


def test_agy_status_error_capacity_remains_capacity_error(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'Selected model is at capacity, please retry'}}), flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    role = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 30, 15, 30)
    with pytest.raises(ModelCapacityError):
        runner._run_once(
            task_id="T-AGY-CAP",
            stage="plan",
            role_cfg=role,
            prompt="hello",
            schema={"type": "object"},
            cwd=tmp_path,
        )


def test_agy_multiline_ndjson_429_rc0_triggers_cooldown_and_failover(tmp_path: Path):
    """Real `agy --output-format stream-json` emits init + step_update + result NDJSON lines and exits 0."""
    cfg = _make_cfg(tmp_path)
    store = TaskStore(tmp_path / "state.db")
    tracker = PoolCooldownTracker(store=store)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)
    fake_agy = tmp_path / "agy"
    err_payload = (
        "RESOURCE_EXHAUSTED (code 429): " + ("upstream detail " * 18)
        + "You have exhausted your quota for this model. Resets in 4h0m23s."
    )
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "model = ''\n"
        "for i, a in enumerate(sys.argv):\n"
        "    if a == '--model' and i + 1 < len(sys.argv):\n"
        "        model = sys.argv[i + 1]\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'conv-ndjson-1'}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-ndjson-1', 'step_index': 1, 'step_type': 'planner', 'state': 'running'}}), flush=True)\n"
        "if 'gemini' in model.lower() or 'carbon' in model.lower():\n"
        f"    print(json.dumps({{'event': 'result', 'result': {{'conversation_id': 'conv-ndjson-1', 'status': 'ERROR', 'error': {err_payload!r}}}}}), flush=True)\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-ndjson-2', 'status': 'OK', 'structured_output': {'ok': True, 'via': model}}}), flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    backup = RoleConfig("supervisor", "agy", "claude-4.5-sonnet", "high", 30, 15, 30)
    primary = RoleConfig(
        "supervisor", "agy", "gemini-4-carbon-high", "high", 30, 15, 30,
        fallback=(backup,),
    )

    # 1. Direct _run_once must raise ModelRateLimitError (never JSONDecodeError) and preserve reset hint
    captured_sids: list[str] = []
    with pytest.raises(ModelRateLimitError) as exc_info:
        runner._run_once(
            task_id="T-AGY-NDJSON-429",
            stage="plan",
            role_cfg=primary,
            prompt="hello",
            schema={"type": "object"},
            cwd=tmp_path,
            on_session_id=captured_sids.append,
        )
    assert "Resets in 4h0m23s" in str(exc_info.value)
    assert captured_sids == ["conv-ndjson-1"]

    # 2. run_structured must write agy:gemini cooldown and fail over to agy:claude_gpt
    failovers: list[tuple[str, str, str]] = []
    res = runner.run_structured(
        task_id="T-AGY-NDJSON-FAILOVER",
        stage="plan",
        role_cfg=primary,
        prompt="hello",
        schema={"type": "object"},
        cwd=tmp_path,
        on_failover=lambda prev, nxt, reason: failovers.append((prev.model, nxt.model, reason)),
    )
    assert res.data["ok"] is True
    assert res.model == "claude-4.5-sonnet"
    assert len(failovers) == 1
    assert failovers[0][0] == "gemini-4-carbon-high"
    assert failovers[0][1] == "claude-4.5-sonnet"
    active = {item["pool_key"]: item for item in runner.cooldowns.list_active()}
    assert "agy:gemini" in active
    assert active["agy:gemini"]["remaining_sec"] > 4 * 3600


def test_agy_multiline_ndjson_capacity_rc0_classified_as_capacity_not_cooldown(tmp_path: Path):
    """Real multi-line NDJSON capacity error with rc=0 must raise ModelCapacityError and NOT write pool cooldown."""
    cfg = _make_cfg(tmp_path)
    store = TaskStore(tmp_path / "state.db")
    tracker = PoolCooldownTracker(store=store)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'conv-cap-1'}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-cap-1', 'step_index': 1, 'step_type': 'planner', 'state': 'running'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-cap-1', 'status': 'ERROR', 'error': 'Selected model is at capacity, please retry'}}), flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    role = RoleConfig("supervisor", "agy", "gemini-4-carbon-high", "high", 30, 15, 30)
    with pytest.raises(ModelCapacityError):
        runner._run_once(
            task_id="T-AGY-NDJSON-CAP",
            stage="plan",
            role_cfg=role,
            prompt="hello",
            schema={"type": "object"},
            cwd=tmp_path,
        )
    assert runner.cooldowns.list_active() == []


def test_classify_app_server_error_preserves_tail_reset_time(tmp_path: Path):
    long_prefix = "x" * 320
    err = classify_app_server_error(
        {
            "message": f"You've hit your usage limit ({long_prefix}) or try again at 3:49 PM.",
            "codexErrorInfo": "usageLimitExceeded",
        },
        session_id="thr-1",
        had_progress=False,
        live_log=tmp_path / "app.live.log",
    )
    assert isinstance(err, ModelRateLimitError)
    assert "try again at 3:49 PM" in str(err)


def test_capacity_error_does_not_write_cross_task_cooldown(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    clock = _FakeClock(datetime(2026, 4, 15, 14, 0, 0, tzinfo=TZ_PLUS8))
    tracker = PoolCooldownTracker(store=store, clock=clock)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)

    role = RoleConfig(
        "dev", "codex", "gpt-5.4", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "agy", "gemini-4-carbon-high", "high", 60, 30, 30),),
    )

    def side_effect(*, role_cfg, **kwargs):
        if role_cfg.cli == "codex":
            raise ModelCapacityError("selected model is at capacity", had_progress=False)
        return RunResult(data={"ok": True}, raw_output="{}", duration_sec=0.1, cli=role_cfg.cli, model=role_cfg.model, effort=role_cfg.effort)

    with patch.object(runner, "_run_once", side_effect=side_effect), patch("devflow.runners.time.sleep"):
        res = runner.run_structured(task_id="T-CAP-1", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path)
    assert res.cli == "agy"
    assert tracker.list_active() == []
    assert store.get_meta(POOL_COOLDOWNS_META_KEY) is None


# ---------------------------------------------------------------------------
# 3. Cross-task skipping, Feishu anti-spam, all-pools fallback, half-open & restart
# ---------------------------------------------------------------------------


def test_cross_task_skip_and_feishu_single_notification_anti_spam(tmp_path: Path):
    cfg = _make_cfg(tmp_path, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    clock = _FakeClock(datetime(2026, 4, 15, 14, 0, 0, tzinfo=TZ_PLUS8))
    tracker = PoolCooldownTracker(store=store, clock=clock)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)
    notifier = Notifier(cfg.feishu, enabled=False)
    posted: list[dict] = []

    def _capture_post(**kwargs):
        posted.append(kwargs)

    notifier.post = _capture_post  # type: ignore[method-assign]
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=runner.registry)

    t1 = store.create_task(chat_id="oc_test", root_message_id="om_1", thread_id=None, project_id=None, request_text="task 1", preset=None)
    t2 = store.create_task(chat_id="oc_test", root_message_id="om_2", thread_id=None, project_id=None, request_text="task 2", preset=None)

    role = RoleConfig(
        "dev", "codex", "gpt-5.4", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "agy", "gemini-4-carbon-high", "high", 60, 30, 30),),
    )
    invoked: list[str] = []

    def side_effect(*, role_cfg, **kwargs):
        invoked.append(f"{role_cfg.cli}/{role_cfg.model}")
        if role_cfg.cli == "codex":
            raise ModelRateLimitError(
                "You've hit your usage limit. try again at 3:49 PM. 日志：`/Users/secret/logs/t1.live.log`",
                had_progress=False,
            )
        return RunResult(data={"ok": True}, raw_output="{}", duration_sec=0.1, cli=role_cfg.cli, model=role_cfg.model, effort=role_cfg.effort)

    with patch.object(runner, "_run_once", side_effect=side_effect), patch("devflow.runners.time.sleep"):
        # Task 1 hits codex 429 -> fails over to agy & posts ONE Feishu alert
        r1 = runner.run_structured(
            task_id=t1.id, stage="dev", role_cfg=role, prompt="p1", schema={}, cwd=tmp_path,
            on_failover=orch._make_failover_notifier(t1, "dev", "dev-r1"),
        )
        assert r1.cli == "agy"
        assert invoked == ["codex/gpt-5.4", "agy/gemini-4-carbon-high"]
        assert len(posted) == 1
        assert "codex" in posted[0]["text"]
        assert "3:49 PM" in posted[0]["text"]
        assert "/Users/secret" not in posted[0]["text"]
        assert "agy/gemini-4-carbon-high" in posted[0]["text"]

        # Task 2 during cooldown: skips codex completely, goes straight to agy, NO extra Feishu alert
        invoked.clear()
        clock.advance(minutes=10)
        r2 = runner.run_structured(
            task_id=t2.id, stage="dev", role_cfg=role, prompt="p2", schema={}, cwd=tmp_path,
            on_failover=orch._make_failover_notifier(t2, "dev", "dev-r1"),
        )
        assert r2.cli == "agy"
        assert invoked == ["agy/gemini-4-carbon-high"]
        assert len(posted) == 1


def test_all_pools_cooling_picks_earliest_expiring_fallback(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    clock = _FakeClock(datetime(2026, 4, 15, 10, 0, 0, tzinfo=TZ_PLUS8))
    tracker = PoolCooldownTracker(store=store, clock=clock)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)

    # codex resets in 2h, agy:gemini resets in 20m -> agy:gemini expires earliest
    tracker.record_rate_limit("codex", "gpt-5.4", "Resets in 2h", cfg.pipeline)
    tracker.record_rate_limit("agy", "gemini-4-carbon-high", "Resets in 20 minutes", cfg.pipeline)

    role = RoleConfig(
        "dev", "codex", "gpt-5.4", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "agy", "gemini-4-carbon-high", "high", 60, 30, 30),),
    )

    # 1. If earliest-expiring fallback still hits 429 -> tries ONLY that pool once, no sleep/comeback
    seen_fail: list[str] = []

    def all_fail(*, role_cfg, **kwargs):
        seen_fail.append(f"{role_cfg.cli}/{role_cfg.model}")
        raise ModelRateLimitError("Resets in 10 minutes", had_progress=False)

    with patch.object(runner, "_run_once", side_effect=all_fail), patch("devflow.runners.time.sleep") as mock_sleep:
        with pytest.raises(ModelRateLimitError):
            runner.run_structured(task_id="T-ALL-1", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path)
    assert seen_fail == ["agy/gemini-4-carbon-high"]
    mock_sleep.assert_not_called()

    # 2. If earliest-expiring fallback succeeds -> clears that pool's cooldown immediately
    seen_ok: list[str] = []

    def ok_now(*, role_cfg, **kwargs):
        seen_ok.append(f"{role_cfg.cli}/{role_cfg.model}")
        return RunResult(data={"ok": True}, raw_output="{}", duration_sec=0.1, cli=role_cfg.cli, model=role_cfg.model, effort=role_cfg.effort)

    with patch.object(runner, "_run_once", side_effect=ok_now):
        res = runner.run_structured(task_id="T-ALL-2", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path)
    assert res.cli == "agy"
    assert seen_ok == ["agy/gemini-4-carbon-high"]
    active_keys = [item["pool_key"] for item in tracker.list_active()]
    assert active_keys == ["codex"]


def test_half_open_recovery_renewal_and_probe_release_on_cancel(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    clock = _FakeClock(datetime(2026, 4, 15, 10, 0, 0, tzinfo=TZ_PLUS8))
    tracker = PoolCooldownTracker(store=store, clock=clock)
    runner = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker)

    role = RoleConfig(
        "dev", "codex", "gpt-5.4", "high", 60, 30, 30,
        fallback=(RoleConfig("dev", "agy", "gemini-4-carbon-high", "high", 60, 30, 30),),
    )
    tracker.record_rate_limit("codex", "gpt-5.4", "try again in 10 minutes", cfg.pipeline)
    assert len(tracker.list_active()) == 1

    # Advance past cooldown_until (10m + 60s = 11m)
    clock.advance(minutes=12)

    # 1. Half-open probe fails with 429 -> renews cooldown WITHOUT firing duplicate failover alert
    failover_calls: list[str] = []

    def probe_fail(*, role_cfg, **kwargs):
        if role_cfg.cli == "codex":
            raise ModelRateLimitError("try again in 5 minutes", had_progress=False)
        return RunResult(data={"ok": True}, raw_output="{}", duration_sec=0.1, cli=role_cfg.cli, model=role_cfg.model, effort=role_cfg.effort)

    with patch.object(runner, "_run_once", side_effect=probe_fail):
        res = runner.run_structured(
            task_id="T-HO-1", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path,
            on_failover=lambda p, n, r: failover_calls.append(r),
        )
    assert res.cli == "agy"
    assert failover_calls == []  # No Feishu spam on half-open renewal!
    assert len(tracker.list_active()) == 1

    # 2. Advance past renewed cooldown, probe interrupted by CancelledError -> _probing_pools released
    clock.advance(minutes=7)
    with patch.object(runner, "_run_once", side_effect=CancelledError("user cancelled")):
        with pytest.raises(CancelledError):
            runner.run_structured(task_id="T-HO-2", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path)
    assert tracker.is_pool_available("codex") is True

    # 3. Next half-open probe succeeds -> clears memory and kv_meta completely
    with patch.object(runner, "_run_once", return_value=RunResult(data={"ok": True}, raw_output="{}", duration_sec=0.1, cli="codex", model="gpt-5.4", effort="high")):
        res2 = runner.run_structured(task_id="T-HO-3", stage="dev", role_cfg=role, prompt="p", schema={}, cwd=tmp_path)
    assert res2.cli == "codex"
    assert tracker.list_active() == []
    assert store.get_meta(POOL_COOLDOWNS_META_KEY) is None


def test_sqlite_persistence_across_restart_and_hot_reload(tmp_path: Path):
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir()
    (bots_dir / "supervisor.env").write_text("FEISHU_APP_ID=a\nFEISHU_APP_SECRET=b\n", encoding="utf-8")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "data_dir": str(tmp_path),
            "feishu": {"chat_id": "oc_1", "owner_open_id": "ou_1", "bots": {"supervisor": {"name": "sup", "env_file": str(bots_dir / "supervisor.env")}}},
            "roles": {"supervisor": {"cli": "codex", "model": "gpt-5.4", "effort": "high"}},
            "projects": {"demo": {"repository": "org/demo"}},
        }),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    clock = _FakeClock(datetime(2026, 4, 15, 10, 0, 0, tzinfo=TZ_PLUS8))

    store1 = TaskStore(cfg.db_path)
    tracker1 = PoolCooldownTracker(store=store1, clock=clock)
    tracker1.record_rate_limit("codex", "gpt-5.4", "try again in 30 minutes", cfg.pipeline)
    tracker1.record_rate_limit("agy", "gemini-4-carbon-high", "try again in 2 minutes", cfg.pipeline)

    # Advance 5 minutes -> agy:gemini expired, codex still active
    clock.advance(minutes=5)

    # Simulate service restart with fresh TaskStore / PoolCooldownTracker / CLIRunner / Orchestrator
    store2 = TaskStore(cfg.db_path)
    tracker2 = PoolCooldownTracker(store=store2, clock=clock)
    runner2 = CLIRunner(cfg, ProcessRegistry(), cooldowns=tracker2)
    orch2 = Orchestrator(cfg, store2, Notifier(cfg.feishu, enabled=False), runner=runner2, registry=runner2.registry)

    active = orch2.list_pool_cooldowns()
    assert [item["pool_key"] for item in active] == ["codex"]
    assert active[0]["source_model"] == "gpt-5.4"
    assert active[0]["remaining_sec"] > 0

    # Hot-reload config must preserve active cooldowns
    reload_config_into(orch2, cfg_path)
    assert [item["pool_key"] for item in orch2.list_pool_cooldowns()] == ["codex"]
