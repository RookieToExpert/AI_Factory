from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from devflow.codex_app_server import CodexAppServerBackend, classify_app_server_error
from devflow.config import PipelineConfig, RoleConfig
from devflow.runners import CLIRunner, CancelledError, ModelCapacityError, ModelRateLimitError, ProcessRegistry
from tests.test_pipeline import _make_cfg


_FAKE_APP_SERVER_SCRIPT = r'''
import json, sys, time

mode = sys.argv[1]
thread_seq = 0
turn_seq = 0
interrupt_count = 0

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"id": req_id, "result": {"userAgent": "fake-codex/0.172.0"}})
    elif method == "initialized":
        continue
    elif method == "account/rateLimits/read":
        send({"id": req_id, "result": {"rateLimits": {"planType": "plus", "primary": {"usedPercent": 12}}}})
    elif method == "thread/start":
        thread_seq += 1
        tid = f"thr-{thread_seq}"
        send({"id": req_id, "result": {"thread": {"id": tid}, "model": params.get("model")}})
    elif method == "thread/resume":
        tid = params["threadId"]
        send({"id": req_id, "result": {"thread": {"id": tid}, "model": params.get("model")}})
    elif method == "turn/start":
        turn_seq += 1
        tid = params["threadId"]
        turn_id = f"turn-{turn_seq}"
        send({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}})
        send({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "inProgress", "items": []}}})

        if mode == "echo_concurrent":
            # Slight delay so two concurrent callers overlap on the same server
            time.sleep(0.08)
            payload = {
                "status": "ok",
                "model": params.get("model"),
                "effort": params.get("effort"),
                "cwd": params.get("cwd"),
                "sandbox": (params.get("sandboxPolicy") or {}).get("type"),
                "policy": params.get("sandboxPolicy"),
                "input_types": [item.get("type") for item in (params.get("input") or [])],
                "has_schema": isinstance(params.get("outputSchema"), dict),
            }
            send({"method": "item/started", "params": {"threadId": tid, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution", "command": "pytest"}}})
            send({"method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution", "command": "pytest", "exitCode": 0}}})
            send({"method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"id": "m1", "type": "agentMessage", "text": json.dumps(payload)}}})
            send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": []}}})
        elif mode == "retry_then_ok":
            send({"method": "error", "params": {"threadId": tid, "turnId": turn_id, "willRetry": True, "error": {"message": "transient overload", "codexErrorInfo": "serverOverloaded"}}})
            time.sleep(0.05)
            send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "m1", "delta": '{"status": "ok", "recovered": true}'}})
            send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": []}}})
        elif mode == "rate_limit":
            send({"method": "error", "params": {"threadId": tid, "turnId": turn_id, "willRetry": False, "error": {"message": "429 Too Many Requests", "codexErrorInfo": "rateLimitExceeded"}}})
            send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"message": "429 Too Many Requests", "codexErrorInfo": "rateLimitExceeded"}, "items": []}}})
        elif mode == "capacity":
            send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"message": "Selected model is at capacity", "codexErrorInfo": "serverOverloaded"}, "items": []}}})
        elif mode == "wait_interrupt":
            # Stay running until turn/interrupt arrives
            continue
        elif mode == "crash_once":
            sys.exit(1)
    elif method == "turn/interrupt":
        interrupt_count += 1
        tid = params["threadId"]
        turn_id = params["turnId"]
        send({"id": req_id, "result": {"interruptCount": interrupt_count}})
        send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted", "items": []}}})
'''


def _make_spawn(tmp_path: Path, modes: list[str], spawn_calls: list[list[str]]):
    script = tmp_path / "fake_app_server.py"
    script.write_text(_FAKE_APP_SERVER_SCRIPT, encoding="utf-8")
    idx = {"n": 0}

    def _spawn(argv: list[str], env: dict[str, str]) -> subprocess.Popen[str]:
        spawn_calls.append(list(argv))
        mode = modes[min(idx["n"], len(modes) - 1)]
        idx["n"] += 1
        return subprocess.Popen(
            [sys.executable, "-u", str(script), mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=True,
        )

    return _spawn


def test_app_server_multimodel_concurrent_turns_and_resume(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    registry = ProcessRegistry()
    spawn_calls: list[list[str]] = []
    backend = CodexAppServerBackend(
        cfg,
        registry,
        spawn_fn=_make_spawn(tmp_path, ["echo_concurrent"], spawn_calls),
    )
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt1.mkdir()
    wt2.mkdir()

    dev_role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 30, 15, 0)
    audit_role = RoleConfig("audit", "codex", "gpt-6.2-sol", "medium", 30, 15, 0)
    results: dict[str, tuple[dict, str | None]] = {}
    errors: list[Exception] = []

    def _run_dev():
        try:
            _, data, sid = backend.run_turn(
                task_id="T-DEV",
                role_cfg=dev_role,
                prompt="implement feature",
                schema={"type": "object"},
                cwd=wt1,
                read_only=False,
                live_log=tmp_path / "dev.live.log",
                images=[img],
            )
            results["dev"] = (data, sid)
        except Exception as exc:
            errors.append(exc)

    def _run_audit():
        try:
            _, data, sid = backend.run_turn(
                task_id="T-AUD",
                role_cfg=audit_role,
                prompt="review diff",
                schema={"type": "object"},
                cwd=wt2,
                read_only=True,
                live_log=tmp_path / "audit.live.log",
            )
            results["audit"] = (data, sid)
        except Exception as exc:
            errors.append(exc)

    try:
        t1 = threading.Thread(target=_run_dev)
        t2 = threading.Thread(target=_run_audit)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        # Only ONE shared app-server subprocess spawned for both concurrent bots/models!
        assert len(spawn_calls) == 1
        assert "--disable" in spawn_calls[0] and "apps" in spawn_calls[0]

        dev_data, dev_sid = results["dev"]
        audit_data, audit_sid = results["audit"]
        assert dev_sid != audit_sid
        assert dev_data["model"] == "gpt-6.2-astra"
        assert dev_data["sandbox"] == "dangerFullAccess"
        assert dev_data["cwd"] == str(wt1)
        assert dev_data["input_types"] == ["text", "localImage"]
        assert dev_data["has_schema"] is True

        assert audit_data["model"] == "gpt-6.2-sol"
        assert audit_data["sandbox"] == "readOnly"
        assert audit_data["cwd"] == str(wt2)
        assert audit_data["input_types"] == ["text"]

        # Resume existing dev thread on the same server
        _, resumed_data, resumed_sid = backend.run_turn(
            task_id="T-DEV",
            role_cfg=dev_role,
            prompt="continue",
            schema={"type": "object"},
            cwd=wt1,
            read_only=False,
            live_log=tmp_path / "dev-r2.live.log",
            resume_session_id=dev_sid,
        )
        assert resumed_sid == dev_sid
        assert resumed_data["model"] == "gpt-6.2-astra"
        assert len(spawn_calls) == 1

        rl = backend.read_rate_limits()
        assert rl["rateLimits"]["planType"] == "plus"
    finally:
        backend.close()


def test_app_server_single_flight_turn_interrupt_on_cancel(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    registry = ProcessRegistry()
    spawn_calls: list[list[str]] = []
    backend = CodexAppServerBackend(
        cfg,
        registry,
        spawn_fn=_make_spawn(tmp_path, ["wait_interrupt"], spawn_calls),
    )
    role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 30, 15, 0)
    caught: list[Exception] = []
    sent_interrupts: list[str] = []

    orig_rpc = backend._rpc_call

    def spy_rpc(method, params, **kwargs):
        if method == "turn/interrupt":
            sent_interrupts.append(params["turnId"])
        return orig_rpc(method, params, **kwargs)

    backend._rpc_call = spy_rpc  # type: ignore[method-assign]

    def _worker():
        try:
            backend.run_turn(
                task_id="T-CANCEL",
                role_cfg=role,
                prompt="wait",
                schema={"type": "object"},
                cwd=tmp_path,
                read_only=False,
                live_log=tmp_path / "cancel.live.log",
            )
        except Exception as exc:
            caught.append(exc)

    try:
        th = threading.Thread(target=_worker)
        th.start()
        time.sleep(0.2)
        # Fire duplicate cancels rapidly -> single-flight guard must only send turn/interrupt ONCE
        assert registry.cancel("T-CANCEL") is True
        registry.cancel("T-CANCEL")
        th.join(timeout=10)
        assert len(caught) == 1 and isinstance(caught[0], CancelledError)
        assert len(sent_interrupts) == 1
    finally:
        backend.close()


def test_app_server_will_retry_recovers_and_terminal_errors_classify_accurately(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    registry = ProcessRegistry()
    role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 30, 15, 0)

    # 1. willRetry=True must NOT abort the turn; turn recovers cleanly
    b_ok = CodexAppServerBackend(cfg, registry, spawn_fn=_make_spawn(tmp_path, ["retry_then_ok"], []))
    try:
        _, data, _ = b_ok.run_turn(
            task_id="T-RETRY",
            role_cfg=role,
            prompt="go",
            schema={"type": "object"},
            cwd=tmp_path,
            read_only=False,
            live_log=tmp_path / "retry.live.log",
        )
        assert data == {"status": "ok", "recovered": True}
    finally:
        b_ok.close()

    # 2. rateLimitExceeded -> ModelRateLimitError (halts same-CLI storm in CLIRunner!)
    b_rl = CodexAppServerBackend(cfg, registry, spawn_fn=_make_spawn(tmp_path, ["rate_limit"], []))
    try:
        with pytest.raises(ModelRateLimitError):
            b_rl.run_turn(
                task_id="T-RL",
                role_cfg=role,
                prompt="go",
                schema={"type": "object"},
                cwd=tmp_path,
                read_only=False,
                live_log=tmp_path / "rl.live.log",
            )
    finally:
        b_rl.close()

    # 3. serverOverloaded -> ModelCapacityError
    b_cap = CodexAppServerBackend(cfg, registry, spawn_fn=_make_spawn(tmp_path, ["capacity"], []))
    try:
        with pytest.raises(ModelCapacityError):
            b_cap.run_turn(
                task_id="T-CAP",
                role_cfg=role,
                prompt="go",
                schema={"type": "object"},
                cwd=tmp_path,
                read_only=False,
                live_log=tmp_path / "cap.live.log",
            )
    finally:
        b_cap.close()

    # 4. httpConnectionFailed 429 dict variant -> ModelRateLimitError
    err_429 = classify_app_server_error(
        {"message": "http failed", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}},
        session_id="s1",
        had_progress=False,
        live_log=tmp_path / "x.log",
    )
    assert isinstance(err_429, ModelRateLimitError)


def test_app_server_auto_restarts_after_crash_and_cli_runner_routes_by_config(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    registry = ProcessRegistry()
    spawn_calls: list[list[str]] = []
    backend = CodexAppServerBackend(
        cfg,
        registry,
        spawn_fn=_make_spawn(tmp_path, ["crash_once", "echo_concurrent"], spawn_calls),
    )
    role = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 30, 15, 0)
    try:
        with pytest.raises(RuntimeError, match="连接意外断开"):
            backend.run_turn(
                task_id="T-CRASH",
                role_cfg=role,
                prompt="boom",
                schema={"type": "object"},
                cwd=tmp_path,
                read_only=False,
                live_log=tmp_path / "crash.live.log",
            )
        # Next call transparently respawns app-server and succeeds
        _, data, _ = backend.run_turn(
            task_id="T-RECOVER",
            role_cfg=role,
            prompt="ok",
            schema={"type": "object"},
            cwd=tmp_path,
            read_only=False,
            live_log=tmp_path / "recover.live.log",
        )
        assert data["status"] == "ok"
        assert len(spawn_calls) == 2

        # Verify CLIRunner routing: default exec vs opt-in app_server
        runner = CLIRunner(cfg, registry, codex_app_server=backend)
        assert runner._resolve_codex_backend() == "exec"

        def exec_release(**kwargs):
            argv = kwargs["argv"]
            assert argv[argv.index("-s") + 1] == "workspace-write"
            assert argv[argv.index("-C") + 1] == str(tmp_path)
            assert "sandbox_workspace_write.exclude_slash_tmp=true" in argv
            assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in argv
            roots = next(arg.split("=", 1)[1] for arg in argv
                         if arg.startswith("sandbox_workspace_write.writable_roots="))
            artifact, = json.loads(roots)
            assert Path(artifact).is_dir() and artifact in argv[-1]
            return 0, '{"status":"ok"}', ""

        monkeypatch.setattr(runner, "_exec", exec_release)
        release = dict(task_id="T-RELEASE", stage="release", role_cfg=role,
                       prompt="accept", schema={"type": "object"}, cwd=tmp_path)
        runner.run_structured(**release)
        monkeypatch.setenv("DEVFLOW_CODEX_BACKEND", "app_server")
        assert runner._resolve_codex_backend() == "app_server"
        policy = runner.run_structured(**release).data["policy"]
        workspace, artifacts = policy["writableRoots"]
        assert workspace == str(tmp_path) and Path(artifacts).name == "artifacts"
        assert policy["type"] == "workspaceWrite"
        assert policy["excludeSlashTmp"] and policy["excludeTmpdirEnvVar"]
        res = runner.run_structured(
            task_id="T-ROUTE",
            stage="dev-r1",
            role_cfg=role,
            prompt="hello",
            schema={"type": "object"},
            cwd=tmp_path,
        )
        assert res.data["status"] == "ok"
        assert res.model == "gpt-6.2-astra"
    finally:
        backend.close()
