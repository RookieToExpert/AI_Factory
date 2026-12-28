"""Native JSON-RPC 2.0 stdio backend for `codex app-server` (zero external dependencies).

Provides persistent multi-model, multi-thread execution over a dedicated local
`codex app-server --listen stdio://` child process while keeping `codex exec`
as a drop-in fallback backend.
"""
from __future__ import annotations

import atexit
import json
import logging
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Callable

from .config import AppConfig, RoleConfig
from .runners import (
    CancelledError,
    ModelCapacityError,
    ModelRateLimitError,
    ProcessRegistry,
    _extract_json_object,
    _kill_pg,
    build_subprocess_env,
)

log = logging.getLogger("devflow.codex_app_server")

_RATE_LIMIT_ERROR_CODES = frozenset({
    "rateLimitExceeded",
    "usageLimitExceeded",
    "apiKeySpendLimitExceeded",
    "projectSpendLimitExceeded",
    "organizationSpendLimitExceeded",
})

_CAPACITY_ERROR_CODES = frozenset({
    "serverOverloaded",
    "policyCapacityUnavailable",
    "flexUnavailable",
})

_RATE_LIMIT_TEXT_MARKERS = (
    "429 too many requests",
    "usage_limit_reached",
    "exceeded retry limit",
    "too many requests",
    "rate_limit_exceeded",
    "usagelimitexceeded",
    "hit your usage limit",
    "individual quota reached",
)

_CAPACITY_TEXT_MARKERS = (
    "selected model is at capacity",
    "model_capacity_exhausted",
    "overloaded",
)


def classify_app_server_error(
    error_obj: dict[str, Any] | None,
    *,
    session_id: str | None,
    had_progress: bool,
    live_log: Path,
) -> Exception:
    """Map structured v2 TurnError / ErrorNotification payloads to DevFlow exceptions."""
    err = error_obj or {}
    msg = str(err.get("message") or "codex app-server turn failed").strip()
    info = err.get("codexErrorInfo")
    extra = str(err.get("additionalDetails") or "").strip()
    detail = f"{msg} ({extra})" if extra and extra not in msg else msg
    lower = detail.lower()

    http_status: int | None = None
    info_code = ""
    if isinstance(info, str):
        info_code = info
    elif isinstance(info, dict):
        http_fail = info.get("httpConnectionFailed")
        if isinstance(http_fail, dict) and isinstance(http_fail.get("httpStatusCode"), int):
            http_status = http_fail["httpStatusCode"]
        elif info:
            info_code = str(next(iter(info.keys())))

    if (
        info_code in _RATE_LIMIT_ERROR_CODES
        or http_status == 429
        or any(m in lower for m in _RATE_LIMIT_TEXT_MARKERS)
    ):
        return ModelRateLimitError(
            f"codex app-server 触发上游 429 频率/配额限流（{info_code or '429'}: {detail[:600]}）。日志：`{live_log}`",
            session_id=session_id,
            had_progress=had_progress,
        )

    if (
        info_code in _CAPACITY_ERROR_CODES
        or any(m in lower for m in _CAPACITY_TEXT_MARKERS)
    ):
        return ModelCapacityError(
            f"codex app-server 模型满载（{info_code or 'capacity'}: {detail[:600]}）。日志：`{live_log}`",
            session_id=session_id,
            had_progress=had_progress,
        )

    code_prefix = f"[{info_code}] " if info_code else ""
    return RuntimeError(f"codex app-server 执行失败 {code_prefix}{detail[:300]}（日志：`{live_log}`）")


class _TurnTracker:
    """Thread-safe collector for a single active turn on a Codex thread."""

    def __init__(
        self,
        thread_id: str,
        live_log: Path,
        on_activity: Callable[[str], None] | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.turn_id: str | None = None
        self.live_log = live_log
        self._on_activity = on_activity
        self.lock = threading.Lock()
        self.done_event = threading.Event()
        self.started_at = time.monotonic()
        self.last_at = self.started_at
        self.label = "初始化中"
        self.had_progress = False
        self.raw_lines: list[str] = []
        self.agent_deltas: list[str] = []
        self.completed_agent_messages: list[str] = []
        self.completed_turn: dict[str, Any] | None = None
        self.terminal_error: dict[str, Any] | None = None
        self.transport_error: str | None = None
        self.interrupt_sent = False
        self._log_fp = live_log.open("w", encoding="utf-8", buffering=1)

    def write_log(self, tag: str, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp} {tag}] {text.rstrip()}\n"
        with self.lock:
            self.raw_lines.append(line)
            try:
                self._log_fp.write(line)
                self._log_fp.flush()
            except OSError:
                pass

    def close_log(self) -> None:
        with self.lock:
            try:
                self._log_fp.close()
            except OSError:
                pass

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        now = time.monotonic()
        notify_label: str | None = None
        with self.lock:
            prev_label = self.label
            self.last_at = now
            if method == "turn/started":
                turn = params.get("turn") or {}
                if turn.get("id") and not self.turn_id:
                    self.turn_id = str(turn["id"])
                self.label = "开始执行"
                self._write_locked("EVT", f"turn/started id={self.turn_id or '-'}")
            elif method == "item/agentMessage/delta":
                delta = str(params.get("delta") or "")
                if delta:
                    self.agent_deltas.append(delta)
                    self.had_progress = True
                    self.label = "输出回复"
            elif method == "item/commandExecution/outputDelta":
                delta = str(params.get("delta") or "")
                if delta:
                    self.had_progress = True
                    self._write_locked("CMD", delta)
            elif method == "item/fileChange/outputDelta":
                delta = str(params.get("delta") or "")
                if delta:
                    self.had_progress = True
                    self._write_locked("PATCH", delta)
            elif method == "item/started":
                item = params.get("item") or {}
                itype = str(item.get("type") or "")
                if itype == "commandExecution":
                    cmd = str(item.get("command") or "")[:80]
                    self.label = f"执行命令 {cmd}" if cmd else "执行命令"
                    self.had_progress = True
                    self._write_locked("TOOL", f"command start: {cmd}")
                elif itype == "fileChange":
                    self.label = "修改文件"
                    self.had_progress = True
                    self._write_locked("TOOL", "fileChange start")
                elif itype == "mcpToolCall":
                    tname = str(item.get("tool") or "")
                    self.label = f"调用工具 {tname}" if tname else "调用 MCP 工具"
                    self.had_progress = True
                    self._write_locked("TOOL", f"mcpToolCall start: {tname}")
            elif method == "item/completed":
                item = params.get("item") or {}
                itype = str(item.get("type") or "")
                if itype == "agentMessage":
                    text = str(item.get("text") or "")
                    if text:
                        self.completed_agent_messages.append(text)
                        self.had_progress = True
                        self.label = "完成文本输出"
                        self._write_locked("MSG", text[:1200])
                elif itype == "commandExecution":
                    cmd = str(item.get("command") or "")[:80]
                    ec = item.get("exitCode")
                    self.had_progress = True
                    self._write_locked("TOOL", f"command done (exit={ec}): {cmd}")
                elif itype == "fileChange":
                    self.had_progress = True
                    changes = item.get("changes") or []
                    self._write_locked("TOOL", f"fileChange done ({len(changes)} changes)")
                elif itype == "mcpToolCall":
                    tname = str(item.get("tool") or "")
                    self.had_progress = True
                    self._write_locked("TOOL", f"mcpToolCall done: {tname}")
            elif method == "thread/tokenUsage/updated":
                usage = params.get("tokenUsage") or {}
                self._write_locked("TOK", json.dumps(usage, ensure_ascii=False))
            elif method == "error":
                err = params.get("error") or {}
                will_retry = bool(params.get("willRetry"))
                info = err.get("codexErrorInfo")
                msg = str(err.get("message") or "")
                self._write_locked(
                    "ERR",
                    f"willRetry={will_retry} code={info} message={msg[:300]}",
                )
                if not will_retry:
                    self.terminal_error = err
                else:
                    self.label = f"Codex 内部重试中 ({info or 'transient'})"
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                self.completed_turn = turn
                status = str(turn.get("status") or "")
                if turn.get("error") and not self.terminal_error:
                    self.terminal_error = turn.get("error")
                self._write_locked("EVT", f"turn/completed status={status}")
                self.done_event.set()
            if self.label != prev_label:
                notify_label = self.label
        if notify_label and self._on_activity is not None:
            try:
                self._on_activity(notify_label)
            except Exception:
                pass

    def _write_locked(self, tag: str, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp} {tag}] {text.rstrip()}\n"
        self.raw_lines.append(line)
        try:
            self._log_fp.write(line)
            self._log_fp.flush()
        except OSError:
            pass

    def final_agent_text(self) -> str:
        with self.lock:
            if self.completed_turn:
                for item in reversed(self.completed_turn.get("items") or []):
                    if isinstance(item, dict) and item.get("type") == "agentMessage":
                        txt = str(item.get("text") or "").strip()
                        if txt:
                            return txt
            if self.completed_agent_messages:
                return self.completed_agent_messages[-1].strip()
            return "".join(self.agent_deltas).strip()


class CodexAppServerBackend:
    """Managed persistent `codex app-server --listen stdio://` JSON-RPC 2.0 client."""

    def __init__(
        self,
        cfg: AppConfig,
        registry: ProcessRegistry,
        *,
        spawn_fn: Callable[[list[str], dict[str, str]], subprocess.Popen[str]] | None = None,
        rpc_timeout_sec: float = 30.0,
        interrupt_grace_sec: float = 10.0,
    ) -> None:
        self.cfg = cfg
        self.registry = registry
        self._spawn_fn = spawn_fn
        self._rpc_timeout_sec = rpc_timeout_sec
        self._interrupt_grace_sec = interrupt_grace_sec

        self._lifecycle_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._trackers: dict[str, _TurnTracker] = {}
        self._closed = False
        self.latest_rate_limits: dict[str, Any] | None = None
        atexit.register(self.close)

    def _default_spawn(self, argv: list[str], env: dict[str, str]) -> subprocess.Popen[str]:
        return subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=True,
        )

    def ensure_started(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("CodexAppServerBackend is closed")
            if self._proc is not None and self._proc.poll() is None:
                return
            self._start_locked()

    def _start_locked(self) -> None:
        env = build_subprocess_env(self.cfg)
        argv = [
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            "--disable",
            "apps",
        ]
        spawn = self._spawn_fn or self._default_spawn
        proc = spawn(argv, env)
        self._proc = proc
        threading.Thread(target=self._reader_loop, args=(proc,), daemon=True).start()
        threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True).start()

        try:
            self._rpc_call(
                "initialize",
                {
                    "clientInfo": {
                        "name": "devflow",
                        "title": "AI Factory DevFlow",
                        "version": "1.0.0",
                    }
                },
                timeout=self._rpc_timeout_sec,
            )
            self._send_json({"method": "initialized"})
        except Exception:
            self._stop_proc_locked()
            raise
        log.info("Started dedicated codex app-server stdio backend (pid=%s)", getattr(proc, "pid", "?"))

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            _kill_pg(proc)

    def close(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            self._stop_proc_locked()

    def _send_json(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise RuntimeError("codex app-server stdin is closed")
            proc.stdin.write(line)
            proc.stdin.flush()

    def _rpc_call(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._state_lock:
            self._next_id += 1
            req_id = self._next_id
            self._pending[req_id] = q
        try:
            self._send_json({"id": req_id, "method": method, "params": params})
            try:
                resp = q.get(timeout=timeout or self._rpc_timeout_sec)
            except queue.Empty as exc:
                raise TimeoutError(f"codex app-server RPC `{method}` timed out") from exc
        finally:
            with self._state_lock:
                self._pending.pop(req_id, None)

        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else None
            raise RuntimeError(f"codex app-server `{method}` failed ({code}): {msg}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for raw_line in stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("Ignoring non-JSON app-server stdout: %s", line[:200])
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_message(msg)
        except Exception:
            log.exception("codex app-server reader loop crashed")
        finally:
            self._handle_disconnect(proc)

    def _stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for line in stderr:
                stripped = line.strip()
                if stripped and "codex_otel." not in stripped:
                    log.debug("codex app-server stderr: %s", stripped[:300])
        except Exception:
            pass

    def _dispatch_message(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

        # 1. Response to one of our client RPC requests
        if has_id and not has_method:
            req_id = msg["id"]
            with self._state_lock:
                waiter = self._pending.get(req_id)
            if waiter is not None:
                try:
                    waiter.put_nowait(msg)
                except queue.Full:
                    pass
            return

        # 2. Server-to-client request (e.g. approval / user input): reject safely in headless mode
        if has_id and has_method:
            log.warning("Rejecting unsupported server request from codex app-server: %s", msg["method"])
            try:
                self._send_json({
                    "id": msg["id"],
                    "error": {
                        "code": -32601,
                        "message": f"Headless DevFlow client cannot interactively answer `{msg['method']}`",
                    },
                })
            except Exception:
                pass
            return

        # 3. Server notification
        if has_method:
            method = msg["method"]
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "account/rateLimits/updated":
                rl = params.get("rateLimits")
                if isinstance(rl, dict):
                    self.latest_rate_limits = rl
                return
            thread_id = params.get("threadId")
            if isinstance(thread_id, str):
                with self._state_lock:
                    tracker = self._trackers.get(thread_id)
                if tracker is not None:
                    tracker.handle_notification(method, params)

    def _handle_disconnect(self, proc: subprocess.Popen[str]) -> None:
        with self._lifecycle_lock:
            if self._proc is proc:
                self._proc = None
        err_resp = {"error": {"code": -32000, "message": "codex app-server process exited unexpectedly"}}
        with self._state_lock:
            pending = list(self._pending.values())
            trackers = list(self._trackers.values())
        for q in pending:
            try:
                q.put_nowait(err_resp)
            except queue.Full:
                pass
        for tracker in trackers:
            with tracker.lock:
                tracker.transport_error = "codex app-server 连接意外断开"
            tracker.done_event.set()

    def _send_interrupt_once(self, tracker: _TurnTracker) -> None:
        with tracker.lock:
            if tracker.interrupt_sent or not tracker.turn_id:
                return
            tracker.interrupt_sent = True
            tid = tracker.thread_id
            turn_id = tracker.turn_id
        try:
            self._rpc_call("turn/interrupt", {"threadId": tid, "turnId": turn_id}, timeout=5.0)
            tracker.write_log("EVT", f"turn/interrupt sent for turn={turn_id}")
        except Exception as exc:
            log.warning("turn/interrupt failed for thread=%s turn=%s: %s", tid, turn_id, exc)

    def read_rate_limits(self) -> dict[str, Any]:
        self.ensure_started()
        res = self._rpc_call("account/rateLimits/read", {})
        if isinstance(res.get("rateLimits"), dict):
            self.latest_rate_limits = res["rateLimits"]
        return res

    def list_models(self) -> dict[str, Any]:
        self.ensure_started()
        return self._rpc_call("model/list", {})

    def run_turn(
        self,
        *,
        task_id: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema: dict[str, Any],
        cwd: Path,
        read_only: bool,
        live_log: Path,
        resume_session_id: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
        images: list[Path] | None = None,
        artifact_dir: Path | None = None,
    ) -> tuple[str, dict[str, Any], str | None]:
        """Execute one structured turn on a fresh or resumed thread via JSON-RPC."""
        if self.registry.is_cancelled(task_id):
            raise CancelledError(f"Task {task_id} was cancelled")

        self.ensure_started()

        sandbox_mode = "read-only" if read_only else "danger-full-access"
        sandbox_policy: dict[str, Any] = (
            {"type": "readOnly"} if read_only else {"type": "dangerFullAccess"}
        )

        # 1. Start or resume thread (per-thread model & cwd isolation!)
        thread_params: dict[str, Any] = {
            "model": role_cfg.model,
            "cwd": str(cwd),
            "approvalPolicy": "never",
            "sandbox": sandbox_mode,
        }
        if artifact_dir is not None:
            # Release live acceptance needs local loopback bind + headless Chrome (blocked by
            # macOS Seatbelt workspace-write), while source integrity is enforced deterministically
            # by verify_release_checkout / verify_and_clean_worktree.
            thread_params["config"] = {
                "shell_environment_policy.set.TMPDIR": str(artifact_dir),
            }
        if role_cfg.service_tier:
            thread_params["serviceTier"] = role_cfg.service_tier

        if resume_session_id:
            thread_params["threadId"] = resume_session_id
            thread_resp = self._rpc_call("thread/resume", thread_params)
        else:
            thread_resp = self._rpc_call("thread/start", thread_params)

        thread_obj = thread_resp.get("thread") if isinstance(thread_resp.get("thread"), dict) else {}
        thread_id = str(thread_obj.get("id") or resume_session_id or "")
        if not thread_id:
            raise RuntimeError(f"codex app-server did not return a thread id: {thread_resp}")

        if on_session_id is not None:
            try:
                on_session_id(thread_id)
            except Exception:
                log.exception("on_session_id callback failed")

        tracker = _TurnTracker(
            thread_id,
            live_log,
            on_activity=lambda lbl: self.registry.update_activity(task_id, lbl),
        )
        tracker.write_log(
            "SYS",
            f"app-server thread={thread_id} model={role_cfg.model} effort={role_cfg.effort} sandbox={sandbox_mode}",
        )
        with self._state_lock:
            self._trackers[thread_id] = tracker

        def _on_cancel() -> None:
            self._send_interrupt_once(tracker)

        self.registry.register_cancel_hook(task_id, _on_cancel)
        try:
            # 2. Build multimodal user input (text + local images)
            inputs: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for img in images or []:
                img_path = Path(img)
                if img_path.is_file():
                    inputs.append({"type": "localImage", "path": str(img_path)})

            turn_params: dict[str, Any] = {
                "threadId": thread_id,
                "input": inputs,
                "model": role_cfg.model,
                "effort": role_cfg.effort,
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "sandboxPolicy": sandbox_policy,
                "outputSchema": schema,
            }
            if role_cfg.service_tier:
                turn_params["serviceTier"] = role_cfg.service_tier

            turn_resp = self._rpc_call("turn/start", turn_params)
            turn_obj = turn_resp.get("turn") if isinstance(turn_resp.get("turn"), dict) else {}
            if turn_obj.get("id"):
                with tracker.lock:
                    tracker.turn_id = str(turn_obj["id"])

            if self.registry.is_cancelled(task_id):
                self._send_interrupt_once(tracker)

            # 3. Wait for terminal turn/completed with idle, deadline, cancel, and heartbeat checks
            deadline = tracker.started_at + role_cfg.timeout_sec
            next_hb = (
                tracker.started_at + role_cfg.heartbeat_sec
                if role_cfg.heartbeat_sec > 0
                else float("inf")
            )
            cancel_deadline: float | None = None

            while not tracker.done_event.wait(timeout=0.25):
                now = time.monotonic()
                if self.registry.is_cancelled(task_id):
                    self._send_interrupt_once(tracker)
                    if cancel_deadline is None:
                        cancel_deadline = now + self._interrupt_grace_sec
                    elif now >= cancel_deadline:
                        raise CancelledError(f"Task {task_id} cancelled")
                    continue

                with tracker.lock:
                    idle_for = now - tracker.last_at
                    last_label = tracker.label

                if role_cfg.idle_timeout_sec > 0 and idle_for >= role_cfg.idle_timeout_sec:
                    self._send_interrupt_once(tracker)
                    tracker.done_event.wait(timeout=min(5.0, self._interrupt_grace_sec))
                    raise TimeoutError(
                        f"codex app-server 连续 {int(idle_for)}s 无任何新进展（最后动作：{last_label}），"
                        f"已触发 turn/interrupt 止损。日志：`{live_log}`"
                    )

                if now >= deadline:
                    self._send_interrupt_once(tracker)
                    tracker.done_event.wait(timeout=min(5.0, self._interrupt_grace_sec))
                    raise TimeoutError(
                        f"codex app-server 达到总时长上限（{role_cfg.timeout_sec}s，最后动作：{last_label}）。"
                        f"日志：`{live_log}`"
                    )

                if on_heartbeat is not None and now >= next_hb:
                    try:
                        on_heartbeat(int(now - tracker.started_at), last_label)
                    except Exception:
                        log.exception("on_heartbeat callback failed")
                    next_hb = now + role_cfg.heartbeat_sec

            if self.registry.is_cancelled(task_id):
                raise CancelledError(f"Task {task_id} cancelled")

            with tracker.lock:
                transport_err = tracker.transport_error
                completed = tracker.completed_turn or {}
                term_err = tracker.terminal_error or completed.get("error")
                had_progress = tracker.had_progress
                raw_output = "".join(tracker.raw_lines)

            if transport_err:
                raise RuntimeError(f"{transport_err}（日志：`{live_log}`）")

            turn_status = str(completed.get("status") or "")
            if turn_status == "interrupted":
                if self.registry.is_cancelled(task_id):
                    raise CancelledError(f"Task {task_id} cancelled")
                raise RuntimeError(f"codex app-server turn 被中断（日志：`{live_log}`）")

            if turn_status == "failed" or term_err:
                raise classify_app_server_error(
                    term_err if isinstance(term_err, dict) else {"message": str(term_err)},
                    session_id=thread_id,
                    had_progress=had_progress,
                    live_log=live_log,
                )

            final_text = tracker.final_agent_text()
            data = _extract_json_object(final_text)
            return raw_output, data, thread_id
        finally:
            self.registry.unregister_cancel_hook(task_id, _on_cancel)
            with self._state_lock:
                if self._trackers.get(thread_id) is tracker:
                    self._trackers.pop(thread_id, None)
            tracker.close_log()
