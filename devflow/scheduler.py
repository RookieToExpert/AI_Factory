"""Small local-time cron scheduler for persisted DevFlow schedules."""
from __future__ import annotations

from datetime import datetime
import logging
import os
from pathlib import Path
import re
import threading
import uuid

from .feishu import IncomingMessage
from .git_ops import ensure_clean_mirror
from .prompts import compose_task_request_text
from .store import _utc_now

log = logging.getLogger("devflow.scheduler")

_PART = re.compile(r"^(\*|\*/[1-9]\d*|\d+|\d+-\d+|\d+,\d+(?:,\d+)*|\d+-\d+/[1-9]\d*)$")
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
_SAFE_TZ_RE = re.compile(r"^[A-Za-z0-9_./+-]{1,64}$")


def detect_host_timezone() -> dict[str, str]:
    """Detect effective local timezone and UTC offset without exposing host/user paths."""
    local_dt = datetime.now().astimezone()
    offset = local_dt.utcoffset()
    if offset is None:
        utc_offset = "UTC+00:00"
    else:
        total_minutes = int(offset.total_seconds() // 60)
        sign = "+" if total_minutes >= 0 else "-"
        abs_min = abs(total_minutes)
        utc_offset = f"UTC{sign}{abs_min // 60:02d}:{abs_min % 60:02d}"

    tz_name = ""
    raw_tz = str(os.environ.get("TZ", "") or "").strip()
    if raw_tz:
        cand = raw_tz.lstrip(":")
        if "zoneinfo/" in cand:
            cand = cand.split("zoneinfo/", 1)[1]
        if cand and not cand.startswith("/") and ".." not in cand and _SAFE_TZ_RE.fullmatch(cand):
            tz_name = cand

    if not tz_name:
        try:
            lt = Path("/etc/localtime")
            if lt.is_symlink() or lt.exists():
                resolved = str(lt.resolve())
                if "zoneinfo/" in resolved:
                    cand = resolved.split("zoneinfo/", 1)[1].strip("/")
                    if cand and ".." not in cand and _SAFE_TZ_RE.fullmatch(cand):
                        tz_name = cand
        except OSError:
            pass

    if not tz_name:
        tz_name = str(local_dt.tzname() or "").strip() or utc_offset

    label = f"{tz_name} ({utc_offset})" if tz_name != utc_offset else utc_offset
    return {
        "timezone": tz_name,
        "utc_offset": utc_offset,
        "timezone_label": label,
    }


def _values(token: str, lo: int, hi: int) -> set[int]:
    if token == "*":
        return set(range(lo, hi + 1))
    if token.startswith("*/"):
        return set(range(lo, hi + 1, int(token[2:])))
    if "/" in token:
        base, step = token.split("/")
        a, b = (int(x) for x in base.split("-"))
        return set(range(a, b + 1, int(step)))
    if "," in token:
        return {int(x) for x in token.split(",")}
    if "-" in token:
        a, b = (int(x) for x in token.split("-"))
        return set(range(a, b + 1))
    return {int(token)}


def validate_cron(expr: str) -> None:
    if not isinstance(expr, str):
        raise ValueError("cron expression must be a string")
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("cron requires five fields")
    for token, (lo, hi) in zip(fields, _RANGES):
        if not _PART.fullmatch(token):
            raise ValueError("invalid cron syntax")
        base = token.split("/", 1)[0]
        for segment in base.split(","):
            if "-" in segment:
                start, end = (int(x) for x in segment.split("-"))
                if start > end:
                    raise ValueError("cron range must be ascending")
        vals = _values(token, lo, hi)
        if any(v < lo or v > hi for v in vals):
            raise ValueError("cron value out of range")


def cron_matches(expr: str, dt: datetime) -> bool:
    validate_cron(expr)
    vals = (dt.minute, dt.hour, dt.day, dt.month, (dt.weekday() + 1) % 7)
    return all(v in _values(token, lo, hi) for token, v, (lo, hi) in zip(expr.split(), vals, _RANGES))


class ScheduleRunner:
    def __init__(self, orch):
        self.orch = orch
        self.last_fired_minute: dict[str, str] = {}
        self._last_invalid_cron_minute: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self._loop, name="devflow-scheduler", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(30):
            try:
                self.tick()
            except Exception:
                log.exception("Scheduler loop tick failed unexpectedly")

    def tick(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        minute = now.strftime("%Y-%m-%d %H:%M")
        fired: list[str] = []
        try:
            rows = self.orch.store.list_schedules()
        except Exception:
            log.exception("Failed to list schedules in tick()")
            return []

        for row in rows:
            sid = str(row.get("id", "<unknown>")) if isinstance(row, dict) else "<unknown>"
            try:
                if not row.get("enabled"):
                    continue
                try:
                    matched = cron_matches(row["cron_expr"], now)
                except Exception:
                    if self._last_invalid_cron_minute.get(sid) != minute:
                        self._last_invalid_cron_minute[sid] = minute
                        log.exception("Invalid cron expression for schedule %s: %r", sid, row.get("cron_expr"))
                    continue
                if matched and self.last_fired_minute.get(sid) != minute:
                    self.last_fired_minute[sid] = minute
                    self.run_now(sid)
                    fired.append(sid)
            except Exception:
                log.exception("Failed to evaluate or trigger schedule %s", sid)
                continue
        return fired

    def run_now(self, schedule_id: str):
        if self.orch.store.get_schedule(schedule_id) is None:
            raise KeyError(schedule_id)
        result: dict = {"schedule_id": schedule_id, "status": "started"}
        threading.Thread(target=lambda: self.execute_schedule(schedule_id), daemon=True).start()
        return result

    def execute_schedule(self, schedule_id: str) -> dict:
        row = self.orch.store.get_schedule(schedule_id)
        if not row:
            raise KeyError(schedule_id)
        started_at = _utc_now()
        try:
            if row["mode"] == "task":
                project_id = str(row.get("project_id") or "").strip() or None
                if project_id and project_id not in self.orch.cfg.projects:
                    raise ValueError(f"unknown project_id: {project_id}")
                project_locked = bool(project_id)
                request_text = compose_task_request_text(
                    self.orch.cfg,
                    row["prompt"],
                    project_id=None,
                    preset=row.get("preset"),
                )
                root = f"schedule-{uuid.uuid4().hex[:12]}"
                message_id = root
                if self.orch.notifier.enabled:
                    feishu_text = f"[项目: {project_id}] {request_text}" if project_locked else request_text
                    message_id = self.orch.notifier.send_chat(
                        self.orch.cfg.feishu.chat_id,
                        feishu_text,
                        f"schedule-{schedule_id}-{root}",
                    )
                msg = IncomingMessage(
                    message_id,
                    self.orch.cfg.feishu.chat_id,
                    None,
                    None,
                    message_id,
                    self.orch.cfg.feishu.owner_open_id,
                    request_text,
                    True,
                    project_id=project_id,
                    project_locked=project_locked,
                )
                self.orch.handle_incoming(msg)
                task = self.orch.store.find_by_thread_or_root(thread_id=message_id, root_id=message_id, parent_id=None)
                summary = f"created task {task.id}" if task else "task submitted"
                finished_at = _utc_now()
                self.orch.store.record_schedule_run(
                    schedule_id, "ok", summary, task.id if task else None,
                    started_at=started_at, finished_at=finished_at,
                )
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
            finished_at = _utc_now()
            self.orch.store.record_schedule_run(
                schedule_id, "ok", summary,
                started_at=started_at, finished_at=finished_at,
            )
            return {"status": "ok", "summary": summary}
        except Exception as exc:
            finished_at = _utc_now()
            self.orch.store.record_schedule_run(
                schedule_id, "failed", str(exc),
                started_at=started_at, finished_at=finished_at,
            )
            return {"status": "failed", "summary": str(exc)}
