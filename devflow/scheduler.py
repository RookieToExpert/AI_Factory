"""Small local-time cron scheduler for persisted DevFlow schedules."""
from __future__ import annotations

from datetime import datetime
import logging
import re
import threading
import time
import uuid
from pathlib import Path

from .feishu import IncomingMessage
from .git_ops import ensure_clean_mirror
from .prompts import build_plan_prompt

log = logging.getLogger("devflow.scheduler")

_PART = re.compile(r"^(\*|\*/[1-9]\d*|\d+|\d+-\d+|\d+,\d+(?:,\d+)*|\d+-\d+/[1-9]\d*)$")
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def _values(token: str, lo: int, hi: int) -> set[int]:
    if token == "*": return set(range(lo, hi + 1))
    if token.startswith("*/"): return set(range(lo, hi + 1, int(token[2:])))
    if "/" in token:
        base, step = token.split("/"); a, b = (int(x) for x in base.split("-")); return set(range(a, b + 1, int(step)))
    if "," in token: return {int(x) for x in token.split(",")}
    if "-" in token:
        a, b = (int(x) for x in token.split("-")); return set(range(a, b + 1))
    return {int(token)}


def validate_cron(expr: str) -> None:
    fields = expr.split()
    if len(fields) != 5: raise ValueError("cron requires five fields")
    for token, (lo, hi) in zip(fields, _RANGES):
        if not _PART.fullmatch(token): raise ValueError("invalid cron syntax")
        base = token.split("/", 1)[0]
        for segment in base.split(","):
            if "-" in segment:
                start, end = (int(x) for x in segment.split("-"))
                if start > end:
                    raise ValueError("cron range must be ascending")
        vals = _values(token, lo, hi)
        if any(v < lo or v > hi for v in vals): raise ValueError("cron value out of range")


def cron_matches(expr: str, dt: datetime) -> bool:
    validate_cron(expr)
    vals = (dt.minute, dt.hour, dt.day, dt.month, (dt.weekday() + 1) % 7)
    return all(v in _values(token, lo, hi) for token, v, (lo, hi) in zip(expr.split(), vals, _RANGES))


class ScheduleRunner:
    def __init__(self, orch):
        self.orch = orch
        self.last_fired_minute: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        if self._thread and self._thread.is_alive(): return self
        self._thread = threading.Thread(target=self._loop, name="devflow-scheduler", daemon=True); self._thread.start(); return self

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(30):
            self.tick()

    def tick(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(); minute = now.strftime("%Y-%m-%d %H:%M"); fired = []
        for row in self.orch.store.list_schedules():
            if row.get("enabled") and cron_matches(row["cron_expr"], now) and self.last_fired_minute.get(row["id"]) != minute:
                self.last_fired_minute[row["id"]] = minute; fired.append(row["id"]); self.run_now(row["id"])
        return fired

    def run_now(self, schedule_id: str):
        if self.orch.store.get_schedule(schedule_id) is None:
            raise KeyError(schedule_id)
        result: dict = {"schedule_id": schedule_id, "status": "started"}
        threading.Thread(target=lambda: self.execute_schedule(schedule_id), daemon=True).start()
        return result

    def execute_schedule(self, schedule_id: str) -> dict:
        row = self.orch.store.get_schedule(schedule_id)
        if not row: raise KeyError(schedule_id)
        try:
            if row["mode"] == "task":
                root = f"schedule-{uuid.uuid4().hex[:12]}"
                message_id = root
                if self.orch.notifier.enabled:
                    message_id = self.orch.notifier.send_chat(
                        self.orch.cfg.feishu.chat_id,
                        row["prompt"],
                        f"schedule-{schedule_id}-{root}",
                    )
                sched_pid = str(row.get("project_id") or "").strip() or None
                sched_locked = bool(sched_pid and sched_pid in self.orch.cfg.projects)
                msg = IncomingMessage(
                    message_id,
                    self.orch.cfg.feishu.chat_id,
                    None,
                    None,
                    message_id,
                    self.orch.cfg.feishu.owner_open_id,
                    row["prompt"],
                    True,
                    project_id=sched_pid if sched_locked else None,
                    project_locked=sched_locked,
                )
                self.orch.handle_incoming(msg)
                task = self.orch.store.find_by_thread_or_root(thread_id=message_id, root_id=message_id, parent_id=None)
                summary = f"created task {task.id}" if task else "task submitted"
                self.orch.store.record_schedule_run(schedule_id, "ok", summary, task.id if task else None)
                return {"status": "ok", "summary": summary, "task_id": task.id if task else None}
            project_id = row.get("project_id")
            mirror = ensure_clean_mirror(self.orch.cfg, self.orch.cfg.projects[project_id]) if project_id else self.orch.cfg.data_dir
            role = self.orch.cfg.role_with_preset("supervisor", row.get("preset"))
            res = self.orch.runner.run_structured(
                task_id=f"schedule-{schedule_id}",
                stage="inspect",
                role_cfg=role,
                prompt=row["prompt"],
                schema={"type": "object"},
                cwd=Path(mirror),
                read_only=True,
            )
            summary = res.data.get("summary") or res.raw_output[:2000]
            violation = getattr(res, "readonly_violation", None)
            if violation is not None:
                warning = violation.format_warning(role.display_name)
                log.warning(
                    "Schedule %s inspect readonly violation: %s (dirs=%s paths=%s fully_reverted=%s)",
                    schedule_id,
                    warning,
                    violation.directories,
                    violation.paths,
                    violation.fully_reverted,
                )
                summary = f"{summary}\n{warning}"
            if self.orch.notifier.enabled:
                self.orch.notifier.send_chat(
                    self.orch.cfg.feishu.chat_id,
                    summary,
                    f"schedule-{schedule_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}",
                )
            self.orch.store.record_schedule_run(schedule_id, "ok", summary)
            return {"status": "ok", "summary": summary}
        except Exception as exc:
            self.orch.store.record_schedule_run(schedule_id, "failed", str(exc)); return {"status": "failed", "summary": str(exc)}
