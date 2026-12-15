"""Single source of truth SQLite state store for DevFlow tasks."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


TERMINAL_STATES = frozenset({"DONE", "FAILED", "CANCELLED"})
ACTIVE_STATES = frozenset({"PLANNING", "DEVELOPING", "AUDITING", "RELEASING"})

TIER_SOURCE_LABELS: dict[str, str] = {
    "manual_tag": "手动指定",
    "manual_preset": "预设指定",
    "manual_command": "手动改档",
    "rule": "关键词规则",
    "model": "模型分诊",
    "default": "未开分诊·默认",
    "fallback": "分诊失败·兜底",
    "auto_escalation": "自动升档",
}


def tier_source_label(source: str | None) -> str:
    """Map an internal tier source key to its Chinese display label."""
    key = str(source or "").strip()
    if not key:
        return ""
    return TIER_SOURCE_LABELS.get(key, key)


def extract_tier_source(tier_history: str | list[dict[str, Any]] | None) -> str | None:
    """Read the latest tier source from the last entry of tier_history."""
    if not tier_history:
        return None
    if isinstance(tier_history, str):
        try:
            items = json.loads(tier_history)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    elif isinstance(tier_history, list):
        items = tier_history
    else:
        return None
    if not isinstance(items, list) or not items:
        return None
    last = items[-1]
    if not isinstance(last, dict):
        return None
    src = str(last.get("source") or "").strip()
    return src or None


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Task:
    id: str
    chat_id: str
    root_message_id: str
    thread_id: str | None
    project_id: str | None
    request_text: str
    preset: str | None
    status: str
    paused_stage: str | None
    branch_name: str | None
    worktree_path: str | None
    base_sha: str | None
    head_sha: str | None
    pr_number: int | None
    pr_url: str | None
    rework_count: int
    last_diff_hash: str | None
    plan_json: str | None
    last_review_json: str | None
    last_question: str | None
    user_notes_json: str
    error_message: str | None
    created_at: str
    updated_at: str
    plan_session_id: str | None = None
    dev_session_id: str | None = None
    dev_session_model: str | None = None
    dev_session_at: str | None = None
    dev_round: int = 0
    tier: str | None = None
    tier_reason: str | None = None
    tier_history: str | None = None

    @property
    def plan(self) -> dict[str, Any] | None:
        return json.loads(self.plan_json) if self.plan_json else None

    @property
    def last_review(self) -> dict[str, Any] | None:
        return json.loads(self.last_review_json) if self.last_review_json else None

    @property
    def user_notes(self) -> list[dict[str, str]]:
        return json.loads(self.user_notes_json) if self.user_notes_json else []

    @property
    def effective_tier(self) -> str:
        t = (self.tier or "").strip().upper()
        return t if t in {"S", "M", "L"} else "M"

    @property
    def tier_history_list(self) -> list[dict[str, Any]]:
        if not self.tier_history:
            return []
        try:
            data = json.loads(self.tier_history)
            return data if isinstance(data, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    @property
    def tier_source(self) -> str | None:
        return extract_tier_source(self.tier_history_list)


class TaskStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    root_message_id TEXT NOT NULL UNIQUE,
                    thread_id TEXT,
                    project_id TEXT,
                    request_text TEXT NOT NULL,
                    preset TEXT,
                    status TEXT NOT NULL,
                    paused_stage TEXT,
                    branch_name TEXT,
                    worktree_path TEXT,
                    base_sha TEXT,
                    head_sha TEXT,
                    pr_number INTEGER,
                    pr_url TEXT,
                    rework_count INTEGER NOT NULL DEFAULT 0,
                    last_diff_hash TEXT,
                    plan_json TEXT,
                    last_review_json TEXT,
                    last_question TEXT,
                    user_notes_json TEXT NOT NULL DEFAULT '[]',
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(thread_id);
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS seen_messages (
                    message_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, project_id TEXT,
                    cron_expr TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'inspect',
                    prompt TEXT NOT NULL, preset TEXT, enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_at TEXT, last_status TEXT, last_summary TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schedule_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, schedule_id TEXT NOT NULL,
                    status TEXT NOT NULL, summary TEXT NOT NULL, task_id TEXT,
                    started_at TEXT NOT NULL, finished_at TEXT,
                    FOREIGN KEY(schedule_id) REFERENCES schedules(id) ON DELETE CASCADE
                );
                """
            )
            # Idempotent schema migration for existing state.db
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            for col in (
                "plan_session_id",
                "dev_session_id",
                "dev_session_model",
                "dev_session_at",
                "tier",
                "tier_reason",
                "tier_history",
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
            if "dev_round" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN dev_round INTEGER NOT NULL DEFAULT 0")

    def mark_message_seen(self, message_id: str) -> bool:
        """Returns True if this message_id is new, False if duplicate."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_messages(message_id, received_at) VALUES (?, ?)",
                (message_id, _utc_now()),
            )
            return cur.rowcount == 1

    def next_task_id(self) -> str:
        prefix = datetime.now().strftime("DF-%m%d-")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE id LIKE ? ORDER BY id DESC LIMIT 1",
                (prefix + "%",),
            ).fetchall()
            if not rows:
                return f"{prefix}001"
            last_num = int(rows[0]["id"].rsplit("-", 1)[-1])
            return f"{prefix}{last_num + 1:03d}"

    def create_task(
        self,
        *,
        chat_id: str,
        root_message_id: str,
        thread_id: str | None,
        project_id: str | None,
        request_text: str,
        preset: str | None,
    ) -> Task:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            task_id = self.next_task_id()
            conn.execute(
                """
                INSERT INTO tasks (
                    id, chat_id, root_message_id, thread_id, project_id,
                    request_text, preset, status, user_notes_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PLANNING', '[]', ?, ?)
                """,
                (task_id, chat_id, root_message_id, thread_id, project_id, request_text, preset, now, now),
            )
        return self.get_task(task_id)  # type: ignore[return-value]

    def _row_to_task(self, row: sqlite3.Row | None) -> Task | None:
        if row is None:
            return None
        return Task(**dict(row))

    def get_task(self, task_id: str) -> Task | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def find_by_thread_or_root(self, *, thread_id: str | None, root_id: str | None, parent_id: str | None) -> Task | None:
        with self._lock, self._connect() as conn:
            for col, val in (("thread_id", thread_id), ("root_message_id", root_id), ("root_message_id", parent_id)):
                if val:
                    row = conn.execute(f"SELECT * FROM tasks WHERE {col} = ?", (val,)).fetchone()
                    if row:
                        return self._row_to_task(row)
        return None

    def list_tasks(self, limit: int = 10, project_id: str | None = None) -> list[Task]:
        with self._lock, self._connect() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                    (project_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [Task(**dict(r)) for r in rows]

    def task_status_counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            return {str(r["status"]): int(r["count"]) for r in conn.execute("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status")}

    def schedule_count(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0])

    def latest_event_id(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    def count_tasks_by_status(self) -> dict[str, int]:
        return self.task_status_counts()

    def count_tasks_with_worktree(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM tasks WHERE worktree_path IS NOT NULL AND worktree_path != ''").fetchone()[0])

    def query_tasks(self, *, project_id=None, statuses=None, exclude_statuses=None, q=None, limit=50, offset=0):
        clauses, params = [], []
        if project_id:
            clauses += ["project_id = ?"]; params += [project_id]
        if statuses:
            clauses += ["status IN (" + ",".join("?" for _ in statuses) + ")"]; params += list(statuses)
        if exclude_statuses:
            clauses += ["status NOT IN (" + ",".join("?" for _ in exclude_statuses) + ")"]; params += list(exclude_statuses)
        if q:
            clauses += ["(instr(lower(id), ?) > 0 OR instr(lower(request_text), ?) > 0 OR instr(lower(project_id), ?) > 0 OR instr(lower(coalesce(cast(pr_number AS TEXT), '')), ?) > 0)"]; params += [q.lower()] * 4
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM tasks" + where, params).fetchone()[0])
            rows = conn.execute("SELECT * FROM tasks" + where + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", [*params, max(1, int(limit)), max(0, int(offset))]).fetchall()
            return [Task(**dict(r)) for r in rows], total

    def update_task(self, task_id: str, **fields: Any) -> Task:
        if not fields:
            t = self.get_task(task_id)
            assert t is not None
            return t
        fields["updated_at"] = _utc_now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [task_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
        t = self.get_task(task_id)
        assert t is not None
        return t

    def append_user_note(self, task_id: str, stage: str, text: str) -> Task:
        with self._lock:
            task = self.get_task(task_id)
            assert task is not None
            notes = task.user_notes
            notes.append({"stage": stage, "text": text, "at": _utc_now()})
            return self.update_task(task_id, user_notes_json=json.dumps(notes, ensure_ascii=False))

    def log_event(self, task_id: str, stage: str, kind: str, summary: str, payload: Any = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    stage,
                    kind,
                    summary,
                    json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                    _utc_now(),
                ),
            )

    def recover_interrupted_on_boot(self) -> list[Task]:
        """Mark tasks left mid-flight before daemon crash as NEEDS_USER (never auto-retry!)."""
        recovered: list[Task] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('PLANNING', 'DEVELOPING', 'AUDITING', 'RELEASING')"
            ).fetchall()
            for row in rows:
                task = Task(**dict(row))
                updated = self.update_task(
                    task.id,
                    status="NEEDS_USER",
                    paused_stage=task.status,
                    last_question=f"服务重启时任务在 {task.status} 阶段中断。回复 `retry` 从当前阶段继续，或 `cancel` 终止。",
                )
                recovered.append(updated)
        return recovered

    def list_events(self, task_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, max(1, limit))).fetchall()
            return [dict(r) for r in reversed(rows)]

    def list_recent_events(self, limit: int = 300) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, limit),)).fetchall()
            return [dict(r) for r in rows]

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM schedules ORDER BY created_at DESC")]

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
            return dict(row) if row else None

    def upsert_schedule(self, schedule_id: str, name: str, project_id: str | None,
                        cron_expr: str, mode: str, prompt: str, preset: str | None = None,
                        enabled: bool = True) -> dict[str, Any]:
        if mode not in {"inspect", "task"}:
            raise ValueError("invalid schedule mode")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute("""INSERT INTO schedules(id,name,project_id,cron_expr,mode,prompt,preset,enabled,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, project_id=excluded.project_id,
                cron_expr=excluded.cron_expr, mode=excluded.mode, prompt=excluded.prompt, preset=excluded.preset,
                enabled=excluded.enabled, updated_at=excluded.updated_at""",
                (schedule_id, name, project_id, cron_expr, mode, prompt, preset, int(enabled), now, now))
        return self.get_schedule(schedule_id)  # type: ignore[return-value]

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
            return cur.rowcount > 0

    def record_schedule_run(self, schedule_id: str, status: str, summary: str, task_id: str | None = None) -> int:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute("INSERT INTO schedule_runs(schedule_id,status,summary,task_id,started_at,finished_at) VALUES(?,?,?,?,?,?)",
                               (schedule_id, status, summary, task_id, now, now))
            conn.execute("UPDATE schedules SET last_run_at=?, last_status=?, last_summary=?, updated_at=? WHERE id=?",
                         (now, status, summary, now, schedule_id))
            return int(cur.lastrowid)

    def list_schedule_runs(self, schedule_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if schedule_id:
                rows = conn.execute("SELECT * FROM schedule_runs WHERE schedule_id=? ORDER BY id DESC LIMIT ?", (schedule_id, max(1, limit))).fetchall()
            else:
                rows = conn.execute("SELECT * FROM schedule_runs ORDER BY id DESC LIMIT ?", (max(1, limit),)).fetchall()
            return [dict(r) for r in rows]
