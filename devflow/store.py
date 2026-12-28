"""Single source of truth SQLite state store for DevFlow tasks."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Collection, Iterator, Mapping


TERMINAL_STATES = frozenset({"DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"})
REOPENABLE_TERMINAL_STATES = frozenset({"DONE", "FAILED", "CANCELLED"})
ACTIVE_STATES = frozenset({"PLANNING", "DEVELOPING", "AUDITING", "RELEASING"})
RESYNCABLE_TERMINAL_STATES = frozenset({"CANCELLED", "FAILED"})


class TaskStateConflictError(ValueError):
    """Raised when a state-mutating task operation conflicts with the task's current lifecycle state."""
TRIVIAL_ACK_WORDS = frozenset({
    "ok", "好的", "好", "收到", "谢谢", "感谢", "多谢", "棒", "赞", "nice", "thanks", "thx", "ty", "lgtm", "great", "cool", "👌", "👍",
})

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


STAGE_ORDER: tuple[str, ...] = (
    "triage",
    "plan",
    "plan_review",
    "dev",
    "audit",
    "release",
    "release_design",
    "inspect",
    "other",
)

_STAGE_SUFFIX_RE = re.compile(r"(?:-(?:fb\d+|r\d+|comeback))+$")


def canonical_stage(raw_stage: str | None) -> str:
    """Normalize step labels like `dev-r2-fb1` or `plan-review` to canonical pipeline stages."""
    text = str(raw_stage or "").strip().lower()
    if not text:
        return "other"
    if text in {"plan_review", "plan-review"} or text.startswith(("plan-review-", "plan_review_")):
        return "plan_review"
    if text.startswith("triage"):
        return "triage"
    if text in {"plan", "planning", "plan-revise"} or text.startswith(("plan-", "plan_")):
        return "plan"
    if text in {"dev", "developing"} or text.startswith(("dev-", "dev_")):
        return "dev"
    if text in {"audit", "auditing"} or text.startswith(("audit-", "audit_")):
        return "audit"
    if text in {"release_design", "release-design"} or text.startswith((
        "release_design-",
        "release_design_",
        "release-design-",
        "release-design_",
    )):
        return "release_design"
    if text in {"release", "releasing"} or text.startswith(("release-", "release_")):
        return "release"
    if text in {"inspect", "schedule"} or text.startswith(("inspect-", "inspect_", "schedule-")):
        return "inspect"
    stripped = _STAGE_SUFFIX_RE.sub("", text)
    if stripped in {"triage", "plan", "plan_review", "dev", "audit", "release", "release_design", "inspect"}:
        return stripped
    return "other"


def _cache_hit_rate(cached_input: int, total_input: int) -> float:
    return round(cached_input / total_input, 4) if total_input > 0 else 0.0


_IMG_TAG_RE = re.compile(r"\[图片:\s*[^\]]+\]")
_REQ_TAG_RE = re.compile(r"(?:^|[\s。，！!?,;；])#(?:fast|heavy|[SML])(?=[\s。，！!?,;；]|$)", re.IGNORECASE)
_PROJ_PREFIX_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,40}\s*[:：]\s*")


def derive_fallback_title(request_text: str | None, *, max_chars: int = 48) -> str:
    """Derive a clean single-line title summary from raw request_text."""
    raw = str(request_text or "")
    cleaned = _IMG_TAG_RE.sub(" ", raw)
    cleaned = _REQ_TAG_RE.sub(" ", cleaned)
    first_line = ""
    for line in cleaned.splitlines():
        s = re.sub(r"\s+", " ", line).strip()
        if s:
            first_line = s
            break
    if not first_line:
        first_line = re.sub(r"\s+", " ", cleaned).strip()
    first_line = _PROJ_PREFIX_RE.sub("", first_line).strip()
    if not first_line:
        return ""
    m_sent = re.search(r"[。！？!?；;]", first_line)
    if m_sent and m_sent.start() >= 4:
        candidate = first_line[: m_sent.start()].strip()
    else:
        candidate = first_line
    if len(candidate) > max_chars:
        return candidate[: max_chars - 1].rstrip() + "…"
    return candidate


def _normalize_utc_iso(raw: str, field_name: str) -> str:
    text = str(raw or "").strip()
    if not text or ("T" not in text and "t" not in text and " " not in text):
        raise ValueError(f"invalid {field_name}")
    parse_val = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(parse_val)
    except ValueError as exc:
        raise ValueError(f"invalid {field_name}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"invalid {field_name}")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_ALLOWED_TASK_SORTS: dict[str, str] = {
    "created_at": "created_at",
    "finished_at": "COALESCE(finished_at, updated_at)",
    "updated_at": "updated_at",
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
    title: str | None = None
    finished_at: str | None = None
    issue_number: int | None = None
    issue_url: str | None = None
    release_text: str | None = None
    merged_sha: str | None = None
    release_status: str | None = None
    release_result_json: str | None = None
    project_locked: int = 0
    conflict_rework_count: int = 0
    audit_review_json: str | None = None
    release_review_json: str | None = None
    test_runs_json: str | None = None

    @property
    def is_dev_queued(self) -> bool:
        """Return True when this task is queued waiting for a project dev concurrency slot."""
        return self.status == "QUEUED" and (
            str(self.paused_stage or "").strip().upper() == "DEVELOPING"
            or bool((self.plan_json or "").strip())
        )

    @property
    def audit_review(self) -> dict[str, Any] | None:
        if not self.audit_review_json:
            return None
        try:
            parsed = json.loads(self.audit_review_json)
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @property
    def release_review(self) -> dict[str, Any] | None:
        if not self.release_review_json:
            return None
        try:
            parsed = json.loads(self.release_review_json)
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @property
    def test_runs(self) -> list[dict[str, Any]]:
        if not self.test_runs_json:
            return []
        try:
            parsed = json.loads(self.test_runs_json)
            return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    @property
    def release_result(self) -> dict[str, Any] | None:
        if not self.release_result_json:
            return None
        try:
            parsed = json.loads(self.release_result_json)
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @property
    def plan(self) -> dict[str, Any] | None:
        return json.loads(self.plan_json) if self.plan_json else None

    @property
    def display_title(self) -> str:
        t = str(self.title or "").strip()
        if t:
            return t
        if self.plan_json:
            try:
                p = json.loads(self.plan_json)
                if isinstance(p, dict):
                    pt = str(p.get("title") or "").strip()
                    if pt:
                        return pt
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        fallback = derive_fallback_title(self.request_text)
        return fallback or self.id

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


def allowed_resume_stages_for_task(
    task: Task,
    configured_projects: Collection[str] | Mapping[str, Any],
) -> list[str]:
    """Single source of truth for valid resume stages when a task is paused in `NEEDS_USER`."""
    if task.status != "NEEDS_USER":
        return []
    if task.merged_sha and str(task.merged_sha).strip():
        return ["RELEASING"]
    paused_stage = str(task.paused_stage or "PLANNING").strip().upper()
    review = task.last_review
    if isinstance(review, dict):
        src = str(review.get("source") or "").strip()
        if src in {"merge_conflict", "rebase_conflict"} and str(review.get("status") or "").strip() != "approved":
            is_pending_conflict = True
        elif src in {"merge_test_failed", "rebase_test_failed", "test_failed", "release_acceptance"}:
            is_pending_conflict = False
        else:
            last_q = (task.last_question or "").lower()
            is_pending_conflict = ("rebase" in last_q or "合并冲突" in last_q) and "测试未通过" not in last_q
    else:
        last_q = (task.last_question or "").lower()
        is_pending_conflict = ("rebase" in last_q or "合并冲突" in last_q) and "测试未通过" not in last_q
    is_conflict = paused_stage == "DEVELOPING" and is_pending_conflict
    has_plan_proj = bool(task.project_id and task.project_id in configured_projects and task.plan)
    has_head = bool(task.head_sha and str(task.head_sha).strip())
    has_pr = bool(task.pr_url and str(task.pr_url).strip() and task.pr_number)

    stages: list[str] = []
    if not is_conflict or paused_stage == "PLANNING":
        stages.append("PLANNING")
    if has_plan_proj:
        stages.append("DEVELOPING")
    if has_plan_proj and has_head and not is_conflict:
        stages.append("AUDITING")
    if has_plan_proj and has_head and has_pr and not is_conflict:
        stages.append("RELEASING")
    return stages


@dataclass
class ReleaseDraftSession:
    root_message_id: str
    thread_id: str | None
    chat_id: str
    project_id: str
    base_hash: str
    request_history_json: str
    draft_json: str | None
    findings_json: str
    questions_json: str
    status: str
    created_at: str
    updated_at: str

    @property
    def request_history(self) -> list[str]:
        try:
            parsed = json.loads(self.request_history_json or "[]")
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    @property
    def draft(self) -> dict[str, Any] | None:
        if not self.draft_json:
            return None
        try:
            parsed = json.loads(self.draft_json)
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @property
    def findings(self) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(self.findings_json or "[]")
            return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    @property
    def questions(self) -> list[str]:
        try:
            parsed = json.loads(self.questions_json or "[]")
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []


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

                CREATE TABLE IF NOT EXISTS kv_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS synced_issues (
                    project_id TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    issue_url TEXT,
                    issue_title TEXT,
                    task_id TEXT,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, issue_number)
                );

                CREATE TABLE IF NOT EXISTS token_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    project_id TEXT,
                    stage TEXT NOT NULL,
                    step_label TEXT NOT NULL,
                    cli TEXT NOT NULL,
                    model TEXT NOT NULL,
                    effort TEXT,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    uncached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    non_cached_tokens INTEGER NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ok',
                    log_file TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'live',
                    created_at TEXT NOT NULL,
                    UNIQUE(task_id, log_file)
                );
                CREATE INDEX IF NOT EXISTS idx_token_usage_task ON token_usage(task_id);
                CREATE INDEX IF NOT EXISTS idx_token_usage_model ON token_usage(model);
                CREATE INDEX IF NOT EXISTS idx_token_usage_created ON token_usage(created_at);
                CREATE INDEX IF NOT EXISTS idx_token_usage_project ON token_usage(project_id);
                CREATE INDEX IF NOT EXISTS idx_token_usage_stage ON token_usage(stage);

                CREATE TABLE IF NOT EXISTS release_draft_sessions (
                    root_message_id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    chat_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL,
                    base_hash TEXT NOT NULL DEFAULT '',
                    request_history_json TEXT NOT NULL DEFAULT '[]',
                    draft_json TEXT,
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    questions_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_release_draft_thread ON release_draft_sessions(thread_id);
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
                "title",
                "finished_at",
                "issue_url",
                "release_text",
                "merged_sha",
                "release_status",
                "release_result_json",
                "audit_review_json",
                "release_review_json",
                "test_runs_json",
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
            if "dev_round" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN dev_round INTEGER NOT NULL DEFAULT 0")
            if "issue_number" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN issue_number INTEGER")
            if "project_locked" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN project_locked INTEGER NOT NULL DEFAULT 0")
            if "conflict_rework_count" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN conflict_rework_count INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_finished_at ON tasks(finished_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_issue ON tasks(project_id, issue_number)")

            # Idempotent backfill for legacy rows: title from plan_json, finished_at from terminal updated_at, project_locked for issues
            conn.execute(
                "UPDATE tasks SET project_locked = 1 "
                "WHERE issue_number IS NOT NULL AND project_locked = 0"
            )
            plan_rows = conn.execute(
                "SELECT id, plan_json FROM tasks "
                "WHERE (title IS NULL OR trim(title) = '') AND plan_json IS NOT NULL AND trim(plan_json) != ''"
            ).fetchall()
            for row in plan_rows:
                try:
                    plan_obj = json.loads(row["plan_json"])
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(plan_obj, dict):
                    plan_title = str(plan_obj.get("title") or "").strip()[:80]
                    if plan_title:
                        conn.execute("UPDATE tasks SET title = ? WHERE id = ?", (plan_title, row["id"]))
            conn.execute(
                "UPDATE tasks SET finished_at = updated_at "
                "WHERE status IN ('DONE', 'FAILED', 'CANCELLED', 'RELEASE_FAILED') AND (finished_at IS NULL OR trim(finished_at) = '')"
            )

    def mark_message_seen(self, message_id: str) -> bool:
        """Returns True if this message_id is new, False if duplicate."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_messages(message_id, received_at) VALUES (?, ?)",
                (message_id, _utc_now()),
            )
            return cur.rowcount == 1

    def _next_task_id_in_conn(self, conn: sqlite3.Connection) -> str:
        prefix = datetime.now().strftime("DF-%m%d-")
        rows = conn.execute(
            "SELECT id FROM tasks WHERE id LIKE ? ORDER BY id DESC LIMIT 1",
            (prefix + "%",),
        ).fetchall()
        if not rows:
            return f"{prefix}001"
        last_num = int(rows[0]["id"].rsplit("-", 1)[-1])
        return f"{prefix}{last_num + 1:03d}"

    def next_task_id(self) -> str:
        with self._lock, self._connect() as conn:
            return self._next_task_id_in_conn(conn)

    def create_task(
        self,
        *,
        chat_id: str,
        root_message_id: str,
        thread_id: str | None,
        project_id: str | None,
        request_text: str,
        preset: str | None,
        release_text: str | None = None,
        project_locked: bool = False,
    ) -> Task:
        now = _utc_now()
        clean_release = (str(release_text).strip() or None) if release_text is not None else None
        locked_int = 1 if project_locked else 0
        with self._lock, self._connect() as conn:
            task_id = self._next_task_id_in_conn(conn)
            conn.execute(
                """
                INSERT INTO tasks (
                    id, chat_id, root_message_id, thread_id, project_id,
                    request_text, preset, status, user_notes_json, release_text,
                    project_locked, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PLANNING', '[]', ?, ?, ?, ?)
                """,
                (
                    task_id,
                    chat_id,
                    root_message_id,
                    thread_id,
                    project_id,
                    request_text,
                    preset,
                    clean_release,
                    locked_int,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)  # type: ignore[return-value]

    def is_issue_synced(self, project_id: str, issue_number: int) -> bool:
        num = int(issue_number)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM synced_issues WHERE project_id = ? AND issue_number = ? LIMIT 1",
                (project_id, num),
            ).fetchone()
            if row is not None:
                return True
            row2 = conn.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND issue_number = ? LIMIT 1",
                (project_id, num),
            ).fetchone()
            return row2 is not None

    def get_issue_tasks(self, project_id: str, issue_number: int) -> list[Task]:
        """Return all tasks associated with `(project_id, issue_number)`, newest first."""
        num = int(issue_number)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND issue_number = ? "
                "ORDER BY created_at DESC, id DESC",
                (project_id, num),
            ).fetchall()
            return [Task(**dict(r)) for r in rows]

    def can_resync_issue(self, project_id: str, issue_number: int) -> bool:
        """Return True iff `(project_id, issue_number)` has no active/paused/DONE/merged tasks and was previously synced."""
        num = int(issue_number)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, merged_sha FROM tasks WHERE project_id = ? AND issue_number = ?",
                (project_id, num),
            ).fetchall()
            if rows:
                return all(
                    str(r["status"]) in RESYNCABLE_TERMINAL_STATES
                    and not (r["merged_sha"] and str(r["merged_sha"]).strip())
                    for r in rows
                )
            synced = conn.execute(
                "SELECT 1 FROM synced_issues WHERE project_id = ? AND issue_number = ? LIMIT 1",
                (project_id, num),
            ).fetchone()
            return synced is not None

    def resyncable_issue_snapshot(self, project_id: str | None = None) -> tuple[set[str], dict[str, int]]:
        """Batch-compute resyncable latest task IDs and per-project resyncable issue counts in one SQL query.

        Returns `(resyncable_task_ids, resyncable_counts_by_project)`.
        Only the latest task of an issue whose tasks are ALL in `CANCELLED`/`FAILED` and unmerged is marked resyncable.
        """
        with self._lock, self._connect() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT id, project_id, issue_number, status, merged_sha FROM tasks "
                    "WHERE project_id = ? AND issue_number IS NOT NULL "
                    "ORDER BY created_at DESC, id DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, project_id, issue_number, status, merged_sha FROM tasks "
                    "WHERE project_id IS NOT NULL AND issue_number IS NOT NULL "
                    "ORDER BY created_at DESC, id DESC"
                ).fetchall()
        latest_by_issue: dict[tuple[str, int], str] = {}
        blocked_issues: set[tuple[str, int]] = set()
        for row in rows:
            pid = str(row["project_id"])
            num = int(row["issue_number"])
            key = (pid, num)
            if key not in latest_by_issue:
                latest_by_issue[key] = str(row["id"])
            has_merged = bool(row["merged_sha"] and str(row["merged_sha"]).strip())
            if str(row["status"]) not in RESYNCABLE_TERMINAL_STATES or has_merged:
                blocked_issues.add(key)

        resyncable_task_ids: set[str] = set()
        resyncable_counts: dict[str, int] = {}
        for key, latest_task_id in latest_by_issue.items():
            if key in blocked_issues:
                continue
            resyncable_task_ids.add(latest_task_id)
            pid = key[0]
            resyncable_counts[pid] = resyncable_counts.get(pid, 0) + 1
        return resyncable_task_ids, resyncable_counts

    def create_issue_task(
        self,
        *,
        chat_id: str,
        root_message_id: str,
        thread_id: str | None,
        project_id: str,
        request_text: str,
        preset: str | None,
        issue_number: int,
        issue_url: str | None,
        issue_title: str | None = None,
        title: str | None = None,
        allow_resync: bool = False,
        release_text: str | None = None,
        initial_status: str = "PLANNING",
    ) -> Task | None:
        """Atomically claim (project_id, issue_number) and insert/update both tasks and synced_issues rows.

        When `allow_resync=False` (default for background polling), returns None if this issue was ever synced.
        When `allow_resync=True` (explicit user resync), succeeds if all existing tasks for this issue are in
        `CANCELLED`/`FAILED` and unmerged, creating a new task while preserving prior task records and events.
        """
        status_val = str(initial_status or "PLANNING").strip().upper()
        if status_val not in {"QUEUED", "PLANNING"}:
            raise ValueError(f"invalid initial_status: {initial_status!r}")
        num = int(issue_number)
        now = _utc_now()
        clean_title = (str(title or "").strip()[:80]) or None
        clean_issue_title = str(issue_title or title or "").strip()[:200] or None
        clean_release = (str(release_text).strip() or None) if release_text is not None else None
        with self._lock, self._connect() as conn:
            if not allow_resync:
                exists_sync = conn.execute(
                    "SELECT 1 FROM synced_issues WHERE project_id = ? AND issue_number = ? LIMIT 1",
                    (project_id, num),
                ).fetchone()
                if exists_sync is not None:
                    return None
                exists_task = conn.execute(
                    "SELECT 1 FROM tasks WHERE project_id = ? AND issue_number = ? LIMIT 1",
                    (project_id, num),
                ).fetchone()
                if exists_task is not None:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO synced_issues(project_id, issue_number, issue_url, issue_title, task_id, synced_at)
                        SELECT project_id, issue_number, COALESCE(issue_url, ?), ?, id, ?
                        FROM tasks WHERE project_id = ? AND issue_number = ? LIMIT 1
                        """,
                        (issue_url, clean_issue_title, now, project_id, num),
                    )
                    return None
            else:
                blocking = conn.execute(
                    "SELECT 1 FROM tasks WHERE project_id = ? AND issue_number = ? "
                    "AND (status NOT IN ('CANCELLED', 'FAILED') OR (merged_sha IS NOT NULL AND trim(merged_sha) != '')) LIMIT 1",
                    (project_id, num),
                ).fetchone()
                if blocking is not None:
                    return None
            task_id = self._next_task_id_in_conn(conn)
            conn.execute(
                """
                INSERT INTO tasks (
                    id, chat_id, root_message_id, thread_id, project_id,
                    request_text, preset, status, user_notes_json, title,
                    issue_number, issue_url, release_text, project_locked, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    task_id,
                    chat_id,
                    root_message_id,
                    thread_id,
                    project_id,
                    request_text,
                    preset,
                    status_val,
                    clean_title,
                    num,
                    issue_url,
                    clean_release,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO synced_issues (
                    project_id, issue_number, issue_url, issue_title, task_id, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, issue_number) DO UPDATE SET
                    issue_url = COALESCE(excluded.issue_url, synced_issues.issue_url),
                    issue_title = COALESCE(excluded.issue_title, synced_issues.issue_title),
                    task_id = excluded.task_id,
                    synced_at = excluded.synced_at
                """,
                (project_id, num, issue_url, clean_issue_title, task_id, now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def count_synced_issues_by_project(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            return {
                str(r["project_id"]): int(r["count"])
                for r in conn.execute(
                    "SELECT project_id, COUNT(*) AS count FROM synced_issues GROUP BY project_id"
                )
            }

    def count_synced_issues(self, project_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM synced_issues WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return int(row[0]) if row else 0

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

    def _row_to_release_draft(self, row: sqlite3.Row | None) -> ReleaseDraftSession | None:
        if row is None:
            return None
        return ReleaseDraftSession(**dict(row))

    def upsert_release_draft_session(
        self,
        *,
        root_message_id: str,
        thread_id: str | None,
        chat_id: str,
        project_id: str,
        base_hash: str,
        request_history: list[str],
        draft: dict[str, Any] | None,
        findings: list[dict[str, Any]],
        questions: list[str],
        status: str = "DRAFT",
    ) -> ReleaseDraftSession:
        now = _utc_now()
        hist_json = json.dumps(list(request_history), ensure_ascii=False)
        draft_json = json.dumps(draft, ensure_ascii=False) if draft is not None else None
        findings_json = json.dumps(list(findings), ensure_ascii=False)
        questions_json = json.dumps(list(questions), ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO release_draft_sessions (
                    root_message_id, thread_id, chat_id, project_id, base_hash,
                    request_history_json, draft_json, findings_json, questions_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root_message_id) DO UPDATE SET
                    thread_id = COALESCE(excluded.thread_id, release_draft_sessions.thread_id),
                    chat_id = COALESCE(NULLIF(excluded.chat_id, ''), release_draft_sessions.chat_id),
                    project_id = excluded.project_id,
                    base_hash = excluded.base_hash,
                    request_history_json = excluded.request_history_json,
                    draft_json = excluded.draft_json,
                    findings_json = excluded.findings_json,
                    questions_json = excluded.questions_json,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    root_message_id,
                    thread_id,
                    chat_id,
                    project_id,
                    base_hash,
                    hist_json,
                    draft_json,
                    findings_json,
                    questions_json,
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM release_draft_sessions WHERE root_message_id = ?",
                (root_message_id,),
            ).fetchone()
            session = self._row_to_release_draft(row)
            assert session is not None
            return session

    def get_release_draft_session(self, root_message_id: str) -> ReleaseDraftSession | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM release_draft_sessions WHERE root_message_id = ?",
                (root_message_id,),
            ).fetchone()
            return self._row_to_release_draft(row)

    def find_release_draft_by_thread_or_root(
        self,
        *,
        thread_id: str | None,
        root_id: str | None,
        parent_id: str | None,
    ) -> ReleaseDraftSession | None:
        with self._lock, self._connect() as conn:
            for col, val in (("thread_id", thread_id), ("root_message_id", root_id), ("root_message_id", parent_id)):
                if val:
                    row = conn.execute(
                        f"SELECT * FROM release_draft_sessions WHERE {col} = ?",
                        (val,),
                    ).fetchone()
                    if row:
                        return self._row_to_release_draft(row)
        return None

    def update_release_draft_session(
        self,
        root_message_id: str,
        **fields: Any,
    ) -> ReleaseDraftSession:
        updates: dict[str, Any] = {}
        for key, val in fields.items():
            if key == "request_history":
                updates["request_history_json"] = json.dumps(list(val), ensure_ascii=False)
            elif key == "draft":
                updates["draft_json"] = json.dumps(val, ensure_ascii=False) if val is not None else None
            elif key == "findings":
                updates["findings_json"] = json.dumps(list(val), ensure_ascii=False)
            elif key == "questions":
                updates["questions_json"] = json.dumps(list(val), ensure_ascii=False)
            elif key in {
                "thread_id",
                "chat_id",
                "project_id",
                "base_hash",
                "request_history_json",
                "draft_json",
                "findings_json",
                "questions_json",
                "status",
            }:
                updates[key] = val
            else:
                raise ValueError(f"Unknown release_draft_sessions field: {key}")
        updates["updated_at"] = _utc_now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE release_draft_sessions SET {cols} WHERE root_message_id = ?",
                [*updates.values(), root_message_id],
            )
            row = conn.execute(
                "SELECT * FROM release_draft_sessions WHERE root_message_id = ?",
                (root_message_id,),
            ).fetchone()
            session = self._row_to_release_draft(row)
            assert session is not None
            return session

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

    def task_status_counts(self, project_id: str | None = None) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS count FROM tasks WHERE project_id = ? GROUP BY status",
                    (project_id,),
                )
            else:
                rows = conn.execute("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status")
            return {str(r["status"]): int(r["count"]) for r in rows}

    def schedule_count(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0])

    def latest_event_id(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    def count_tasks_by_status(self, project_id: str | None = None) -> dict[str, int]:
        return self.task_status_counts(project_id=project_id)

    def count_tasks_with_worktree(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM tasks WHERE worktree_path IS NOT NULL AND worktree_path != ''").fetchone()[0])

    def query_tasks(
        self,
        *,
        project_id=None,
        statuses=None,
        exclude_statuses=None,
        q=None,
        days: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        ts_from: str | None = None,
        ts_to: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
        limit=50,
        offset=0,
    ):
        sort_key = str(sort or "created_at").strip().lower()
        if sort_key not in _ALLOWED_TASK_SORTS:
            raise ValueError("invalid sort")
        order_key = str(order or "desc").strip().lower()
        if order_key not in {"asc", "desc"}:
            raise ValueError("invalid order")

        clauses, params = [], []
        if project_id:
            clauses += ["project_id = ?"]; params += [project_id]
        if statuses:
            clauses += ["status IN (" + ",".join("?" for _ in statuses) + ")"]; params += list(statuses)
        if exclude_statuses:
            clauses += ["status NOT IN (" + ",".join("?" for _ in exclude_statuses) + ")"]; params += list(exclude_statuses)
        if q:
            q_low = str(q).lower()
            clauses += [
                "(instr(lower(id), ?) > 0 OR instr(lower(coalesce(title, '')), ?) > 0 "
                "OR instr(lower(request_text), ?) > 0 OR instr(lower(coalesce(project_id, '')), ?) > 0 "
                "OR instr(lower(coalesce(cast(pr_number AS TEXT), '')), ?) > 0 "
                "OR instr(lower(coalesce(cast(issue_number AS TEXT), '')), ?) > 0)"
            ]
            params += [q_low] * 6
        if days is not None:
            days_int = int(days)
            if days_int <= 0:
                raise ValueError("invalid days")
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days_int)).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses += ["COALESCE(finished_at, updated_at) >= ?"]
            params += [cutoff]
        if ts_from:
            norm_from = _normalize_utc_iso(ts_from, "ts_from")
            clauses += ["COALESCE(finished_at, updated_at) >= ?"]
            params += [norm_from]
        elif date_from:
            df = str(date_from).strip()
            if not _DATE_RE.fullmatch(df):
                raise ValueError("invalid date_from")
            try:
                datetime.strptime(df, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("invalid date_from") from exc
            clauses += ["COALESCE(finished_at, updated_at) >= ?"]
            params += [f"{df}T00:00:00Z"]
        if ts_to:
            norm_to = _normalize_utc_iso(ts_to, "ts_to")
            clauses += ["COALESCE(finished_at, updated_at) < ?"]
            params += [norm_to]
        elif date_to:
            dt = str(date_to).strip()
            if not _DATE_RE.fullmatch(dt):
                raise ValueError("invalid date_to")
            try:
                datetime.strptime(dt, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("invalid date_to") from exc
            clauses += ["COALESCE(finished_at, updated_at) <= ?"]
            params += [f"{dt}T23:59:59Z"]

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sort_expr = _ALLOWED_TASK_SORTS[sort_key]
        order_dir = "ASC" if order_key == "asc" else "DESC"
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM tasks" + where, params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM tasks{where} ORDER BY {sort_expr} {order_dir}, id {order_dir} LIMIT ? OFFSET ?",
                [*params, max(1, int(limit)), max(0, int(offset))],
            ).fetchall()
            return [Task(**dict(r)) for r in rows], total

    def update_task(self, task_id: str, *, touch_updated_at: bool = True, **fields: Any) -> Task:
        if not fields:
            t = self.get_task(task_id)
            assert t is not None
            return t
        now = _utc_now()
        if touch_updated_at:
            fields["updated_at"] = now
        if "status" in fields:
            new_status = str(fields["status"] or "")
            if new_status in TERMINAL_STATES:
                if "finished_at" not in fields:
                    fields["finished_at"] = now
            else:
                if "finished_at" not in fields:
                    fields["finished_at"] = None
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [task_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
            if fields.get("project_id"):
                conn.execute(
                    "UPDATE token_usage SET project_id = ? WHERE task_id = ? AND (project_id IS NULL OR project_id = '')",
                    (fields["project_id"], task_id),
                )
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

    def claim_task_reopen(
        self,
        task_id: str,
        feedback: str,
        *,
        event_summary: str | None = None,
    ) -> tuple[Task, str | None] | None:
        """Atomically reopen a task from DONE/FAILED/CANCELLED back to PLANNING.

        Appends the FOLLOWUP note, resets per-run artifacts & sessions (including `plan_session_id`),
        logs the `reopened` event in the same transaction, and returns `(updated_task, prev_worktree_path)`.
        Returns `None` if the task does not exist or is not in a reopenable terminal state.
        """
        now = _utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND status IN ('DONE', 'FAILED', 'CANCELLED')",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            prev_status = str(row["status"])
            prev_pr = f"（上次 PR：{row['pr_url']}）" if row["pr_url"] else ""
            prev_worktree_path = str(row["worktree_path"]) if row["worktree_path"] else None
            try:
                notes = json.loads(row["user_notes_json"] or "[]")
                if not isinstance(notes, list):
                    notes = []
            except (TypeError, ValueError, json.JSONDecodeError):
                notes = []
            notes.append({
                "stage": "FOLLOWUP",
                "text": f"[基于已结束状态 {prev_status}{prev_pr} 的后续反馈] {feedback}",
                "at": now,
            })
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'PLANNING',
                    paused_stage = NULL,
                    branch_name = NULL,
                    worktree_path = NULL,
                    base_sha = NULL,
                    head_sha = NULL,
                    merged_sha = NULL,
                    release_status = NULL,
                    release_result_json = NULL,
                    pr_number = NULL,
                    pr_url = NULL,
                    rework_count = 0,
                    conflict_rework_count = 0,
                    last_diff_hash = NULL,
                    last_review_json = NULL,
                    audit_review_json = NULL,
                    release_review_json = NULL,
                    test_runs_json = NULL,
                    plan_session_id = NULL,
                    dev_session_id = NULL,
                    dev_session_model = NULL,
                    dev_session_at = NULL,
                    last_question = NULL,
                    error_message = NULL,
                    finished_at = NULL,
                    user_notes_json = ?,
                    updated_at = ?
                WHERE id = ? AND status IN ('DONE', 'FAILED', 'CANCELLED')
                """,
                (json.dumps(notes, ensure_ascii=False), now, task_id),
            )
            if cur.rowcount == 0:
                return None
            summary_text = event_summary if event_summary is not None else f"同话题继续反馈: {feedback[:120]}"
            conn.execute(
                """
                INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, "PLANNING", "reopened", summary_text, None, now),
            )
            updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            assert updated_row is not None
            return Task(**dict(updated_row)), prev_worktree_path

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

    def claim_task_release(
        self,
        task_id: str,
        *,
        allow_legacy_needs_user: bool = False,
        release_status: str = "running",
    ) -> Task | None:
        """Atomically transition a merged task into RELEASING + running to prevent duplicate releases."""
        now = _utc_now()
        where_status = "status IN ('AWAITING_RELEASE', 'RELEASE_FAILED')"
        if allow_legacy_needs_user:
            where_status = (
                "(status IN ('AWAITING_RELEASE', 'RELEASE_FAILED') "
                "OR (status = 'NEEDS_USER' AND paused_stage = 'RELEASING' AND merged_sha IS NOT NULL AND trim(merged_sha) != ''))"
            )
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE tasks
                SET status = 'RELEASING',
                    paused_stage = NULL,
                    release_status = ?,
                    error_message = NULL,
                    finished_at = NULL,
                    updated_at = ?
                WHERE id = ? AND {where_status}
                """,
                (release_status, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def cancel_task_if_active(self, task_id: str, reason: str = "cancelled") -> Task | None:
        """Atomically transition a non-terminal task to CANCELLED. Returns None if already terminal or missing."""
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'CANCELLED',
                    error_message = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ?
                  AND status NOT IN ('DONE', 'FAILED', 'CANCELLED', 'RELEASE_FAILED')
                """,
                (reason, now, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    @staticmethod
    def _count_project_dev_slots_in_conn(
        conn: sqlite3.Connection,
        project_id: str,
        *,
        exclude_task_id: str | None = None,
    ) -> int:
        """Count tasks currently occupying a project's dev concurrency slot.

        Unmerged tasks in DEVELOPING/AUDITING/RELEASING, or paused at NEEDS_USER in
        those delivery stages, hold a slot to prevent concurrent edits on hot files.
        """
        sql = """
            SELECT COUNT(*) FROM tasks
            WHERE project_id = ?
              AND (merged_sha IS NULL OR trim(merged_sha) = '')
              AND (
                  status IN ('DEVELOPING', 'AUDITING', 'RELEASING')
                  OR (status = 'NEEDS_USER' AND paused_stage IN ('DEVELOPING', 'AUDITING', 'RELEASING'))
              )
        """
        params: list[Any] = [project_id]
        if exclude_task_id:
            sql += " AND id != ?"
            params.append(exclude_task_id)
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _count_queued_dev_tasks_in_conn(
        conn: sqlite3.Connection,
        project_id: str,
        *,
        exclude_task_id: str | None = None,
    ) -> int:
        sql = """
            SELECT COUNT(*) FROM tasks
            WHERE project_id = ?
              AND status = 'QUEUED'
              AND paused_stage = 'DEVELOPING'
              AND plan_json IS NOT NULL
              AND trim(plan_json) != ''
        """
        params: list[Any] = [project_id]
        if exclude_task_id:
            sql += " AND id != ?"
            params.append(exclude_task_id)
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    def count_project_dev_slots(self, project_id: str) -> int:
        """Return the number of tasks currently occupying a project's dev concurrency slot."""
        with self._lock, self._connect() as conn:
            return self._count_project_dev_slots_in_conn(conn, project_id)

    def list_queued_dev_tasks(self, project_id: str | None = None) -> list[Task]:
        """Return tasks waiting in the project dev concurrency queue in strict FIFO order."""
        with self._lock, self._connect() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE project_id = ?
                      AND status = 'QUEUED'
                      AND paused_stage = 'DEVELOPING'
                      AND plan_json IS NOT NULL
                      AND trim(plan_json) != ''
                    ORDER BY updated_at ASC, id ASC
                    """,
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE status = 'QUEUED'
                      AND paused_stage = 'DEVELOPING'
                      AND plan_json IS NOT NULL
                      AND trim(plan_json) != ''
                    ORDER BY updated_at ASC, id ASC
                    """
                ).fetchall()
            return [Task(**dict(r)) for r in rows]

    def get_dev_queue_ahead_count(self, task_id: str) -> int:
        """Return the number of queued dev tasks ahead of `task_id` in the same project."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT project_id, status, paused_stage, updated_at FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if not row or row["status"] != "QUEUED" or row["paused_stage"] != "DEVELOPING" or not row["project_id"]:
                return 0
            ahead = conn.execute(
                """
                SELECT COUNT(*) FROM tasks
                WHERE project_id = ?
                  AND status = 'QUEUED'
                  AND paused_stage = 'DEVELOPING'
                  AND plan_json IS NOT NULL
                  AND trim(plan_json) != ''
                  AND (updated_at < ? OR (updated_at = ? AND id < ?))
                """,
                (row["project_id"], row["updated_at"], row["updated_at"], task_id),
            ).fetchone()
            return int(ahead[0]) if ahead else 0

    def claim_awaiting_go(self, task_id: str, *, max_dev_concurrency: int = 0) -> Task | None:
        """Atomically transition AWAITING_GO -> DEVELOPING, or QUEUED(DEVELOPING) when dev slots are full."""
        now = _utc_now()
        limit = max(0, int(max_dev_concurrency or 0))
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND status = 'AWAITING_GO'",
                (task_id,),
            ).fetchone()
            if existing is None:
                return None
            project_id = str(existing["project_id"] or "").strip()
            should_queue = False
            occupied = 0
            queued_ahead = 0
            if limit > 0 and project_id:
                occupied = self._count_project_dev_slots_in_conn(conn, project_id, exclude_task_id=task_id)
                queued_ahead = self._count_queued_dev_tasks_in_conn(conn, project_id, exclude_task_id=task_id)
                should_queue = occupied >= limit or queued_ahead > 0
            if should_queue:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'QUEUED',
                        paused_stage = 'DEVELOPING',
                        error_message = NULL,
                        finished_at = NULL,
                        updated_at = ?
                    WHERE id = ? AND status = 'AWAITING_GO'
                    """,
                    (now, task_id),
                )
                if cur.rowcount != 1:
                    return None
                conn.execute(
                    """
                    INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                    VALUES (?, 'QUEUED', 'dev_queued', ?, ?, ?)
                    """,
                    (
                        task_id,
                        f"项目 {project_id} 开发并发已满（占用 {occupied}/{limit}，前方 {queued_ahead} 个排队），进入开发队列",
                        json.dumps(
                            {
                                "project_id": project_id,
                                "occupied": occupied,
                                "max_dev_concurrency": limit,
                                "queued_ahead": queued_ahead,
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'DEVELOPING',
                        paused_stage = NULL,
                        error_message = NULL,
                        finished_at = NULL,
                        updated_at = ?
                    WHERE id = ? AND status = 'AWAITING_GO'
                    """,
                    (now, task_id),
                )
                if cur.rowcount != 1:
                    return None
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def complete_plan_and_claim_dev(
        self,
        task_id: str,
        *,
        project_id: str,
        plan_json: str,
        title: str | None = None,
        max_dev_concurrency: int = 0,
    ) -> Task:
        """Atomically persist plan for an auto-approved task and either claim a dev slot or enqueue in QUEUED(DEVELOPING)."""
        now = _utc_now()
        limit = max(0, int(max_dev_concurrency or 0))
        with self._lock, self._connect() as conn:
            occupied = 0
            queued_ahead = 0
            should_queue = False
            if limit > 0 and project_id:
                occupied = self._count_project_dev_slots_in_conn(conn, project_id, exclude_task_id=task_id)
                queued_ahead = self._count_queued_dev_tasks_in_conn(conn, project_id, exclude_task_id=task_id)
                should_queue = occupied >= limit or queued_ahead > 0

            fields: dict[str, Any] = {
                "project_id": project_id,
                "plan_json": plan_json,
                "status": "QUEUED" if should_queue else "DEVELOPING",
                "paused_stage": "DEVELOPING" if should_queue else None,
                "last_question": None,
                "finished_at": None,
                "updated_at": now,
            }
            if title is not None:
                fields["title"] = title
            cols = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", [*fields.values(), task_id])
            if project_id:
                conn.execute(
                    "UPDATE token_usage SET project_id = ? WHERE task_id = ? AND (project_id IS NULL OR project_id = '')",
                    (project_id, task_id),
                )
            if should_queue:
                conn.execute(
                    """
                    INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                    VALUES (?, 'QUEUED', 'dev_queued', ?, ?, ?)
                    """,
                    (
                        task_id,
                        f"项目 {project_id} 开发并发已满（占用 {occupied}/{limit}，前方 {queued_ahead} 个排队），进入开发队列",
                        json.dumps(
                            {
                                "project_id": project_id,
                                "occupied": occupied,
                                "max_dev_concurrency": limit,
                                "queued_ahead": queued_ahead,
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            task = self._row_to_task(row)
            assert task is not None
            return task

    def claim_next_queued_dev_task(self, project_id: str, max_dev_concurrency: int) -> Task | None:
        """Atomically claim the earliest FIFO dev-queued task for `project_id` if a dev slot is free."""
        now = _utc_now()
        limit = max(0, int(max_dev_concurrency or 0))
        with self._lock, self._connect() as conn:
            if limit > 0:
                occupied = self._count_project_dev_slots_in_conn(conn, project_id)
                if occupied >= limit:
                    return None
            candidate = conn.execute(
                """
                SELECT id FROM tasks
                WHERE project_id = ?
                  AND status = 'QUEUED'
                  AND paused_stage = 'DEVELOPING'
                  AND plan_json IS NOT NULL
                  AND trim(plan_json) != ''
                ORDER BY updated_at ASC, id ASC
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            if candidate is None:
                return None
            cand_id = str(candidate["id"])
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'DEVELOPING',
                    paused_stage = NULL,
                    error_message = NULL,
                    finished_at = NULL,
                    updated_at = ?
                WHERE id = ?
                  AND status = 'QUEUED'
                  AND paused_stage = 'DEVELOPING'
                  AND plan_json IS NOT NULL
                  AND trim(plan_json) != ''
                """,
                (now, cand_id),
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                """
                INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                VALUES (?, 'DEVELOPING', 'dev_queue_claimed', ?, ?, ?)
                """,
                (
                    cand_id,
                    f"已获取项目 {project_id} 开发并发槽位，准备基于最新主干创建工作区开始开发",
                    json.dumps({"project_id": project_id, "max_dev_concurrency": limit}, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cand_id,)).fetchone()
            return self._row_to_task(row)

    def claim_needs_user_resume(self, task_id: str, to_status: str) -> Task | None:
        """Atomically transition NEEDS_USER -> target active stage."""
        target = str(to_status or "").strip().upper()
        if target not in ACTIVE_STATES:
            raise ValueError(f"invalid resume target status: {to_status!r}")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    paused_stage = NULL,
                    error_message = NULL,
                    finished_at = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'NEEDS_USER'
                """,
                (target, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def skip_release_if_pending(
        self,
        task_id: str,
        release_result_json: str,
        reason: str = "跳过发布",
    ) -> Task | None:
        """Atomically archive a merged task awaiting/failing release as DONE (mutually exclusive with claim_task_release)."""
        _ = reason
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'DONE',
                    paused_stage = NULL,
                    release_status = 'skipped',
                    release_result_json = ?,
                    error_message = NULL,
                    last_question = NULL,
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ?
                  AND (
                    status IN ('AWAITING_RELEASE', 'RELEASE_FAILED')
                    OR (
                        status = 'NEEDS_USER'
                        AND paused_stage = 'RELEASING'
                        AND merged_sha IS NOT NULL
                        AND trim(merged_sha) != ''
                    )
                  )
                """,
                (release_result_json, now, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def clear_worktree_path(self, task_id: str) -> Task | None:
        """Clear worktree_path without bumping updated_at."""
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE tasks SET worktree_path = NULL WHERE id = ?", (task_id,))
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def list_queued_issue_tasks(self) -> list[Task]:
        """Return all GitHub Issue tasks waiting in QUEUED state without a generated plan, FIFO order."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE issue_number IS NOT NULL
                  AND status = 'QUEUED'
                  AND (plan_json IS NULL OR trim(plan_json) = '')
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
            return [Task(**dict(r)) for r in rows]

    def claim_queued_task(self, task_id: str) -> Task | None:
        """Atomically transition a plan-queued `QUEUED` task (without `plan_json`) to `PLANNING` and record `plan_started`.

        Uses a conditional SQLite UPDATE (`WHERE id = ? AND status = 'QUEUED' AND (plan_json IS NULL OR trim(plan_json) = '')`)
        in a single transaction so concurrent workers can claim a queued planning task at most once,
        never resurrect a cancelled task, and never hijack a dev-queued task.
        """
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'PLANNING',
                    paused_stage = NULL,
                    error_message = NULL,
                    finished_at = NULL,
                    updated_at = ?
                WHERE id = ?
                  AND status = 'QUEUED'
                  AND (plan_json IS NULL OR trim(plan_json) = '')
                """,
                (now, task_id),
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                """
                INSERT INTO events (task_id, stage, kind, summary, payload_json, created_at)
                VALUES (?, 'PLANNING', 'plan_started', ?, NULL, ?)
                """,
                (task_id, "已获取规划并发槽位，开始分诊与方案规划", now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def cancel_claimed_plan_if_planning(self, task_id: str) -> Task | None:
        """Ensure a task cancelled concurrently with `claim_queued_task` stays `CANCELLED`.

        Conditionally updates only when `status = 'PLANNING'` so an already-committed
        `cancel_task` write (with its `error_message` / `finished_at`) is preserved untouched.
        """
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'CANCELLED',
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE id = ? AND status = 'PLANNING'
                """,
                (now, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def get_issue_task_manual_tier(self, task_id: str) -> str | None:
        """Read persisted `manual_tier` from the task's `issue_synced`/`issue_resynced` event payload."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload_json FROM events
                WHERE task_id = ? AND kind IN ('issue_synced', 'issue_resynced')
                ORDER BY id DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        if not row or not row["payload_json"]:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        tier = str(payload.get("manual_tier") or "").strip().upper()
        return tier if tier in {"S", "M", "L"} else None

    def recover_interrupted_on_boot(self) -> list[Task]:
        """Recover tasks interrupted by daemon crash/reboot without auto-retrying.

        Tasks in `QUEUED` are intentionally left untouched so `IssueSyncRunner.start()` can
        re-enqueue them. Legacy or edge-case Issue tasks still in `PLANNING` that never actually
        started planning (no plan_json/plan_session_id/tier and no plan_started/triaged/triage_skipped
        events) are normalized back to `QUEUED` instead of being paused as `NEEDS_USER`.
        Merged tasks interrupted during post-merge release are marked `RELEASE_FAILED` (or
        `NEEDS_USER(RELEASING)` for legacy deploy) so operators verify remote state first.
        """
        recovered: list[Task] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('PLANNING', 'DEVELOPING', 'AUDITING', 'RELEASING')"
            ).fetchall()
            for row in rows:
                task = Task(**dict(row))
                if task.status == "RELEASING" and task.merged_sha and str(task.merged_sha).strip():
                    if task.release_status == "legacy_running":
                        updated = self.update_task(
                            task.id,
                            status="NEEDS_USER",
                            paused_stage="RELEASING",
                            release_status="failed",
                            last_question=(
                                f"服务重启时合并后部署中断（代码已合并至 `{task.merged_sha[:8]}`）。"
                                "请先核实远端是否已完成部署，再回复 `retry` 仅重新执行部署，或 `cancel` 终止。"
                            ),
                        )
                    else:
                        updated = self.update_task(
                            task.id,
                            status="RELEASE_FAILED",
                            paused_stage=None,
                            release_status="failed",
                            error_message=(
                                f"服务重启时合并后发布中断（代码已合并至 `{task.merged_sha[:8]}`）。"
                                "请先核实远端是否已触发发布，再决定是否回复 `release` 重试。"
                            ),
                        )
                    recovered.append(updated)
                    continue
                if (
                    task.status == "PLANNING"
                    and task.issue_number is not None
                    and not (task.plan_json or "").strip()
                    and not (task.plan_session_id or "").strip()
                    and not (task.tier or "").strip()
                ):
                    started = conn.execute(
                        "SELECT 1 FROM events WHERE task_id = ? AND kind IN ('plan_started', 'triaged', 'triage_skipped', 'reopened') LIMIT 1",
                        (task.id,),
                    ).fetchone()
                    if started is None:
                        self.update_task(task.id, status="QUEUED", paused_stage=None)
                        continue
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

    def record_schedule_run(
        self,
        schedule_id: str,
        status: str,
        summary: str,
        task_id: str | None = None,
        *,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> int:
        now = _utc_now()
        started = started_at or now
        finished = finished_at or now
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO schedule_runs(schedule_id,status,summary,task_id,started_at,finished_at) VALUES(?,?,?,?,?,?)",
                (schedule_id, status, summary, task_id, started, finished),
            )
            conn.execute(
                "UPDATE schedules SET last_run_at=?, last_status=?, last_summary=?, updated_at=? WHERE id=?",
                (finished, status, summary, finished, schedule_id),
            )
            return int(cur.lastrowid)

    def list_schedule_runs(self, schedule_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if schedule_id:
                rows = conn.execute(
                    "SELECT sr.*, s.name AS schedule_name, s.mode AS schedule_mode "
                    "FROM schedule_runs sr LEFT JOIN schedules s ON s.id = sr.schedule_id "
                    "WHERE sr.schedule_id=? ORDER BY sr.id DESC LIMIT ?",
                    (schedule_id, max(1, limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT sr.*, s.name AS schedule_name, s.mode AS schedule_mode "
                    "FROM schedule_runs sr LEFT JOIN schedules s ON s.id = sr.schedule_id "
                    "ORDER BY sr.id DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Metadata & Token Usage Persistence / Analytics
    # ------------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_meta(self, key: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM kv_meta WHERE key = ?", (key,))
            return cur.rowcount > 0

    def record_token_usage(
        self,
        *,
        task_id: str,
        project_id: str | None,
        stage: str,
        step_label: str,
        cli: str,
        model: str,
        effort: str | None = None,
        input_tokens: int = 0,
        uncached_input_tokens: int = 0,
        cached_input_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        total_tokens: int = 0,
        non_cached_tokens: int | None = None,
        duration_sec: float = 0.0,
        status: str = "ok",
        log_file: str,
        source: str = "live",
        created_at: str | None = None,
        upsert: bool = True,
    ) -> bool:
        """Persist a single CLI attempt's token usage idempotently by `(task_id, log_file)`."""
        lf = str(log_file or "").strip()
        if not lf:
            raise ValueError("log_file must be non-empty for idempotent token_usage recording")
        u_in = max(0, int(uncached_input_tokens or 0))
        c_in = max(0, int(cached_input_tokens or 0))
        c_wr = max(0, int(cache_write_tokens or 0))
        out = max(0, int(output_tokens or 0))
        reas = max(0, int(reasoning_tokens or 0))
        tot_in = max(max(0, int(input_tokens or 0)), u_in + c_in + c_wr)
        tot = max(max(0, int(total_tokens or 0)), tot_in + out)
        if tot <= 0:
            return False
        nc = max(0, int(non_cached_tokens)) if non_cached_tokens is not None else (u_in + c_wr + out)
        canon_stage = canonical_stage(stage or step_label)
        step = str(step_label or stage or canon_stage).strip()
        ts = created_at or _utc_now()
        params = (
            str(task_id),
            str(project_id) if project_id else None,
            canon_stage,
            step,
            str(cli or "unknown"),
            str(model or "unknown"),
            str(effort) if effort else None,
            tot_in,
            u_in,
            c_in,
            c_wr,
            out,
            reas,
            tot,
            nc,
            float(duration_sec or 0.0),
            str(status or "ok"),
            lf,
            str(source or "live"),
            ts,
        )
        if upsert:
            sql = """
                INSERT INTO token_usage (
                    task_id, project_id, stage, step_label, cli, model, effort,
                    input_tokens, uncached_input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, non_cached_tokens,
                    duration_sec, status, log_file, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, log_file) DO UPDATE SET
                    project_id = COALESCE(excluded.project_id, token_usage.project_id),
                    stage = excluded.stage,
                    step_label = excluded.step_label,
                    cli = excluded.cli,
                    model = excluded.model,
                    effort = COALESCE(excluded.effort, token_usage.effort),
                    input_tokens = excluded.input_tokens,
                    uncached_input_tokens = excluded.uncached_input_tokens,
                    cached_input_tokens = excluded.cached_input_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens,
                    reasoning_tokens = excluded.reasoning_tokens,
                    total_tokens = excluded.total_tokens,
                    non_cached_tokens = excluded.non_cached_tokens,
                    duration_sec = excluded.duration_sec,
                    status = excluded.status,
                    source = excluded.source
            """
        else:
            sql = """
                INSERT OR IGNORE INTO token_usage (
                    task_id, project_id, stage, step_label, cli, model, effort,
                    input_tokens, uncached_input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, non_cached_tokens,
                    duration_sec, status, log_file, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        with self._lock, self._connect() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def get_tasks_token_totals(self, task_ids: list[str] | tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Batch-aggregate token totals for a list of task_ids in a single SQL query."""
        ids = [str(tid) for tid in task_ids if tid]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        sql = f"""
            SELECT
                task_id,
                COUNT(*) AS calls,
                SUM(input_tokens) AS input_tokens,
                SUM(uncached_input_tokens) AS uncached_input_tokens,
                SUM(cached_input_tokens) AS cached_input_tokens,
                SUM(cache_write_tokens) AS cache_write_tokens,
                SUM(output_tokens) AS output_tokens,
                SUM(reasoning_tokens) AS reasoning_tokens,
                SUM(total_tokens) AS total_tokens,
                SUM(non_cached_tokens) AS non_cached_tokens,
                SUM(duration_sec) AS duration_sec,
                MAX(CASE WHEN source = 'backfill_estimated' THEN 1 ELSE 0 END) AS has_estimated
            FROM token_usage
            WHERE task_id IN ({placeholders})
            GROUP BY task_id
        """
        out: dict[str, dict[str, Any]] = {}
        with self._lock, self._connect() as conn:
            for row in conn.execute(sql, ids).fetchall():
                inp = int(row["input_tokens"] or 0)
                cached = int(row["cached_input_tokens"] or 0)
                out[str(row["task_id"])] = {
                    "calls": int(row["calls"] or 0),
                    "input_tokens": inp,
                    "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
                    "cached_input_tokens": cached,
                    "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "non_cached_tokens": int(row["non_cached_tokens"] or 0),
                    "duration_sec": round(float(row["duration_sec"] or 0.0), 1),
                    "cache_hit_rate": _cache_hit_rate(cached, inp),
                    "has_estimated": bool(row["has_estimated"]),
                }
        return out

    def get_tasks_latest_runtime_hints(self, task_ids: list[str] | tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Batch-fetch latest persisted model/stage/event/duration hints for tasks in 2 SQL queries."""
        ids = [str(tid) for tid in task_ids if tid]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        out: dict[str, dict[str, Any]] = {
            tid: {
                "stage": None,
                "step_label": None,
                "cli": None,
                "model": None,
                "effort": None,
                "last_event_stage": None,
                "last_event_kind": None,
                "last_event_summary": None,
                "last_event_at": None,
                "event_duration_sec": 0.0,
            }
            for tid in ids
        }
        has_tu_model: set[str] = set()
        with self._lock, self._connect() as conn:
            tu_rows = conn.execute(
                f"""
                SELECT tu.task_id, tu.stage, tu.step_label, tu.cli, tu.model, tu.effort
                FROM token_usage tu
                INNER JOIN (
                    SELECT task_id, MAX(id) AS max_id
                    FROM token_usage
                    WHERE task_id IN ({placeholders})
                    GROUP BY task_id
                ) latest ON tu.id = latest.max_id
                """,
                ids,
            ).fetchall()
            for row in tu_rows:
                tid = str(row["task_id"])
                h = out.get(tid)
                if h is None:
                    continue
                h["stage"] = canonical_stage(row["stage"])
                h["step_label"] = str(row["step_label"] or row["stage"] or "") or None
                h["cli"] = str(row["cli"] or "") or None
                h["model"] = str(row["model"] or "") or None
                h["effort"] = str(row["effort"] or "") or None
                if h["model"]:
                    has_tu_model.add(tid)

            ev_rows = conn.execute(
                f"""
                SELECT task_id, stage, kind, summary, payload_json, created_at
                FROM events
                WHERE task_id IN ({placeholders})
                ORDER BY id ASC
                """,
                ids,
            ).fetchall()
            for row in ev_rows:
                tid = str(row["task_id"])
                h = out.get(tid)
                if h is None:
                    continue
                kind = str(row["kind"] or "")
                stage = str(row["stage"] or "")
                summary = str(row["summary"] or "").strip()
                created_at = str(row["created_at"] or "")
                if kind != "tier_outcome":
                    h["last_event_stage"] = stage or None
                    h["last_event_kind"] = kind or None
                    h["last_event_summary"] = summary or None
                    h["last_event_at"] = created_at or None
                raw_p = row["payload_json"]
                if not raw_p:
                    continue
                try:
                    parsed = json.loads(raw_p)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                meta = parsed.get("_meta")
                if not isinstance(meta, dict):
                    continue
                dur = meta.get("duration_sec")
                if isinstance(dur, (int, float)) and dur > 0:
                    h["event_duration_sec"] = round(float(h["event_duration_sec"]) + float(dur), 1)
                # Keep latest event _meta as fallback when token_usage has no model for this task
                if tid not in has_tu_model and meta.get("model"):
                    h["model"] = str(meta.get("model") or "") or None
                    h["cli"] = str(meta.get("cli") or "") or h["cli"]
                    h["effort"] = str(meta.get("effort") or "") or h["effort"]
                    ev_stage = (
                        "plan_review" if kind == "plan_review"
                        else ("triage" if kind == "triaged" else canonical_stage(stage))
                    )
                    h["stage"] = ev_stage
                    h["step_label"] = ev_stage
        return out

    def get_task_token_usage(self, task_id: str) -> dict[str, Any]:
        """Return full token breakdown (`totals`, `by_stage`, `steps`) for a single task."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM token_usage WHERE task_id = ? ORDER BY created_at ASC, id ASC",
                (task_id,),
            ).fetchall()

        steps: list[dict[str, Any]] = []
        stage_buckets: dict[str, dict[str, Any]] = {}
        totals = {
            "calls": 0,
            "input_tokens": 0,
            "uncached_input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "non_cached_tokens": 0,
            "duration_sec": 0.0,
            "cache_hit_rate": 0.0,
            "has_estimated": False,
        }
        for row in rows:
            inp = int(row["input_tokens"] or 0)
            u_in = int(row["uncached_input_tokens"] or 0)
            c_in = int(row["cached_input_tokens"] or 0)
            c_wr = int(row["cache_write_tokens"] or 0)
            out = int(row["output_tokens"] or 0)
            reas = int(row["reasoning_tokens"] or 0)
            tot = int(row["total_tokens"] or 0)
            nc = int(row["non_cached_tokens"] or 0)
            dur = round(float(row["duration_sec"] or 0.0), 1)
            src = str(row["source"] or "live")
            est = src == "backfill_estimated"
            st = canonical_stage(row["stage"])

            steps.append({
                "id": int(row["id"]),
                "stage": st,
                "step_label": str(row["step_label"] or st),
                "cli": str(row["cli"] or ""),
                "model": str(row["model"] or ""),
                "effort": row["effort"] or "",
                "input_tokens": inp,
                "uncached_input_tokens": u_in,
                "cached_input_tokens": c_in,
                "cache_write_tokens": c_wr,
                "output_tokens": out,
                "reasoning_tokens": reas,
                "total_tokens": tot,
                "non_cached_tokens": nc,
                "cache_hit_rate": _cache_hit_rate(c_in, inp),
                "duration_sec": dur,
                "status": str(row["status"] or "ok"),
                "log_file": str(row["log_file"] or ""),
                "source": src,
                "estimated": est,
                "created_at": str(row["created_at"] or ""),
            })

            totals["calls"] += 1
            totals["input_tokens"] += inp
            totals["uncached_input_tokens"] += u_in
            totals["cached_input_tokens"] += c_in
            totals["cache_write_tokens"] += c_wr
            totals["output_tokens"] += out
            totals["reasoning_tokens"] += reas
            totals["total_tokens"] += tot
            totals["non_cached_tokens"] += nc
            totals["duration_sec"] = round(float(totals["duration_sec"]) + dur, 1)
            if est:
                totals["has_estimated"] = True

            b = stage_buckets.setdefault(
                st,
                {
                    "stage": st,
                    "calls": 0,
                    "input_tokens": 0,
                    "uncached_input_tokens": 0,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "total_tokens": 0,
                    "non_cached_tokens": 0,
                    "duration_sec": 0.0,
                    "has_estimated": False,
                },
            )
            b["calls"] += 1
            b["input_tokens"] += inp
            b["uncached_input_tokens"] += u_in
            b["cached_input_tokens"] += c_in
            b["cache_write_tokens"] += c_wr
            b["output_tokens"] += out
            b["reasoning_tokens"] += reas
            b["total_tokens"] += tot
            b["non_cached_tokens"] += nc
            b["duration_sec"] = round(float(b["duration_sec"]) + dur, 1)
            if est:
                b["has_estimated"] = True

        totals["cache_hit_rate"] = _cache_hit_rate(totals["cached_input_tokens"], totals["input_tokens"])
        stage_rank = {name: idx for idx, name in enumerate(STAGE_ORDER)}
        by_stage: list[dict[str, Any]] = []
        for st, b in sorted(stage_buckets.items(), key=lambda kv: (stage_rank.get(kv[0], 99), kv[0])):
            b["cache_hit_rate"] = _cache_hit_rate(b["cached_input_tokens"], b["input_tokens"])
            b["share_pct"] = round(b["total_tokens"] * 100.0 / totals["total_tokens"], 1) if totals["total_tokens"] > 0 else 0.0
            b["non_cached_share_pct"] = round(b["non_cached_tokens"] * 100.0 / totals["non_cached_tokens"], 1) if totals["non_cached_tokens"] > 0 else 0.0
            by_stage.append(b)

        return {
            "totals": totals,
            "by_stage": by_stage,
            "steps": steps,
            "has_estimated": bool(totals["has_estimated"]),
        }

    def query_token_analytics(
        self,
        *,
        days: int | None = None,
        configured_models: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Aggregate multi-perspective token analytics (`by_model`, `by_stage`, `by_project`, `top_tasks`)."""
        where = ""
        params: list[Any] = []
        if days is not None and int(days) > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%SZ")
            where = " WHERE tu.created_at >= ?"
            params.append(cutoff)

        with self._lock, self._connect() as conn:
            sum_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS calls,
                    COUNT(DISTINCT tu.task_id) AS tasks,
                    COALESCE(SUM(tu.input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(tu.uncached_input_tokens), 0) AS uncached_input_tokens,
                    COALESCE(SUM(tu.cached_input_tokens), 0) AS cached_input_tokens,
                    COALESCE(SUM(tu.cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(tu.output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(tu.reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(tu.total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(tu.non_cached_tokens), 0) AS non_cached_tokens,
                    COALESCE(SUM(tu.duration_sec), 0) AS duration_sec,
                    COALESCE(MAX(CASE WHEN tu.source = 'backfill_estimated' THEN 1 ELSE 0 END), 0) AS has_estimated
                FROM token_usage tu
                {where}
                """,
                params,
            ).fetchone()

            model_rows = conn.execute(
                f"""
                SELECT
                    tu.model AS model,
                    MIN(tu.cli) AS cli,
                    COUNT(*) AS calls,
                    COUNT(DISTINCT tu.task_id) AS tasks,
                    SUM(tu.input_tokens) AS input_tokens,
                    SUM(tu.uncached_input_tokens) AS uncached_input_tokens,
                    SUM(tu.cached_input_tokens) AS cached_input_tokens,
                    SUM(tu.cache_write_tokens) AS cache_write_tokens,
                    SUM(tu.output_tokens) AS output_tokens,
                    SUM(tu.reasoning_tokens) AS reasoning_tokens,
                    SUM(tu.total_tokens) AS total_tokens,
                    SUM(tu.non_cached_tokens) AS non_cached_tokens,
                    SUM(tu.duration_sec) AS duration_sec,
                    MAX(CASE WHEN tu.source = 'backfill_estimated' THEN 1 ELSE 0 END) AS has_estimated
                FROM token_usage tu
                {where}
                GROUP BY tu.model
                ORDER BY total_tokens DESC, tu.model ASC
                """,
                params,
            ).fetchall()

            stage_rows = conn.execute(
                f"""
                SELECT
                    tu.stage AS stage,
                    COUNT(*) AS calls,
                    COUNT(DISTINCT tu.task_id) AS tasks,
                    SUM(tu.input_tokens) AS input_tokens,
                    SUM(tu.uncached_input_tokens) AS uncached_input_tokens,
                    SUM(tu.cached_input_tokens) AS cached_input_tokens,
                    SUM(tu.cache_write_tokens) AS cache_write_tokens,
                    SUM(tu.output_tokens) AS output_tokens,
                    SUM(tu.reasoning_tokens) AS reasoning_tokens,
                    SUM(tu.total_tokens) AS total_tokens,
                    SUM(tu.non_cached_tokens) AS non_cached_tokens,
                    SUM(tu.duration_sec) AS duration_sec,
                    MAX(CASE WHEN tu.source = 'backfill_estimated' THEN 1 ELSE 0 END) AS has_estimated
                FROM token_usage tu
                {where}
                GROUP BY tu.stage
                ORDER BY total_tokens DESC, tu.stage ASC
                """,
                params,
            ).fetchall()

            project_rows = conn.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(tu.project_id, ''), NULLIF(t.project_id, ''), '未归属') AS project_id,
                    COUNT(*) AS calls,
                    COUNT(DISTINCT tu.task_id) AS tasks,
                    SUM(tu.input_tokens) AS input_tokens,
                    SUM(tu.uncached_input_tokens) AS uncached_input_tokens,
                    SUM(tu.cached_input_tokens) AS cached_input_tokens,
                    SUM(tu.cache_write_tokens) AS cache_write_tokens,
                    SUM(tu.output_tokens) AS output_tokens,
                    SUM(tu.reasoning_tokens) AS reasoning_tokens,
                    SUM(tu.total_tokens) AS total_tokens,
                    SUM(tu.non_cached_tokens) AS non_cached_tokens,
                    SUM(tu.duration_sec) AS duration_sec,
                    MAX(CASE WHEN tu.source = 'backfill_estimated' THEN 1 ELSE 0 END) AS has_estimated
                FROM token_usage tu
                LEFT JOIN tasks t ON t.id = tu.task_id
                {where}
                GROUP BY COALESCE(NULLIF(tu.project_id, ''), NULLIF(t.project_id, ''), '未归属')
                ORDER BY total_tokens DESC, project_id ASC
                """,
                params,
            ).fetchall()

            top_task_rows = conn.execute(
                f"""
                SELECT
                    tu.task_id AS task_id,
                    COALESCE(NULLIF(t.project_id, ''), NULLIF(MAX(tu.project_id), ''), '') AS project_id,
                    t.status AS status,
                    t.tier AS tier,
                    t.request_text AS request_text,
                    t.pr_number AS pr_number,
                    t.updated_at AS updated_at,
                    t.release_status AS release_status,
                    t.release_result_json AS release_result_json,
                    t.merged_sha AS merged_sha,
                    t.plan_json AS plan_json,
                    COUNT(*) AS calls,
                    SUM(tu.input_tokens) AS input_tokens,
                    SUM(tu.uncached_input_tokens) AS uncached_input_tokens,
                    SUM(tu.cached_input_tokens) AS cached_input_tokens,
                    SUM(tu.cache_write_tokens) AS cache_write_tokens,
                    SUM(tu.output_tokens) AS output_tokens,
                    SUM(tu.reasoning_tokens) AS reasoning_tokens,
                    SUM(tu.total_tokens) AS total_tokens,
                    SUM(tu.non_cached_tokens) AS non_cached_tokens,
                    SUM(tu.duration_sec) AS duration_sec,
                    MAX(CASE WHEN tu.source = 'backfill_estimated' THEN 1 ELSE 0 END) AS has_estimated
                FROM token_usage tu
                LEFT JOIN tasks t ON t.id = tu.task_id
                {where}
                GROUP BY tu.task_id
                ORDER BY total_tokens DESC, tu.task_id DESC
                LIMIT 10
                """,
                params,
            ).fetchall()

        total_tasks = int(sum_row["tasks"] or 0)
        total_tokens = int(sum_row["total_tokens"] or 0)
        total_non_cached = int(sum_row["non_cached_tokens"] or 0)
        total_inp = int(sum_row["input_tokens"] or 0)
        total_cached = int(sum_row["cached_input_tokens"] or 0)
        summary = {
            "calls": int(sum_row["calls"] or 0),
            "tasks": total_tasks,
            "input_tokens": total_inp,
            "uncached_input_tokens": int(sum_row["uncached_input_tokens"] or 0),
            "cached_input_tokens": total_cached,
            "cache_write_tokens": int(sum_row["cache_write_tokens"] or 0),
            "output_tokens": int(sum_row["output_tokens"] or 0),
            "reasoning_tokens": int(sum_row["reasoning_tokens"] or 0),
            "total_tokens": total_tokens,
            "non_cached_tokens": total_non_cached,
            "duration_sec": round(float(sum_row["duration_sec"] or 0.0), 1),
            "avg_tokens_per_task": round(total_tokens / total_tasks) if total_tasks > 0 else 0,
            "avg_non_cached_per_task": round(total_non_cached / total_tasks) if total_tasks > 0 else 0,
            "cache_hit_rate": _cache_hit_rate(total_cached, total_inp),
            "has_estimated": bool(sum_row["has_estimated"]),
        }

        by_model: list[dict[str, Any]] = []
        seen_models: set[str] = set()
        for row in model_rows:
            calls = int(row["calls"] or 0)
            inp = int(row["input_tokens"] or 0)
            cached = int(row["cached_input_tokens"] or 0)
            tot = int(row["total_tokens"] or 0)
            nc = int(row["non_cached_tokens"] or 0)
            model_name = str(row["model"] or "")
            seen_models.add(model_name)
            by_model.append({
                "model": model_name,
                "cli": str(row["cli"] or ""),
                "calls": calls,
                "tasks": int(row["tasks"] or 0),
                "input_tokens": inp,
                "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
                "cached_input_tokens": cached,
                "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                "output_tokens": int(row["output_tokens"] or 0),
                "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                "total_tokens": tot,
                "non_cached_tokens": nc,
                "avg_tokens_per_call": round(tot / calls) if calls > 0 else 0,
                "avg_non_cached_per_call": round(nc / calls) if calls > 0 else 0,
                "duration_sec": round(float(row["duration_sec"] or 0.0), 1),
                "cache_hit_rate": _cache_hit_rate(cached, inp),
                "has_estimated": bool(row["has_estimated"]),
            })
        for model_name in configured_models or ():
            m = str(model_name or "").strip()
            if m and m not in seen_models:
                seen_models.add(m)
                by_model.append({
                    "model": m,
                    "cli": "",
                    "calls": 0,
                    "tasks": 0,
                    "input_tokens": 0,
                    "uncached_input_tokens": 0,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "total_tokens": 0,
                    "non_cached_tokens": 0,
                    "avg_tokens_per_call": 0,
                    "avg_non_cached_per_call": 0,
                    "duration_sec": 0.0,
                    "cache_hit_rate": 0.0,
                    "has_estimated": False,
                })

        by_stage: list[dict[str, Any]] = []
        for row in stage_rows:
            calls = int(row["calls"] or 0)
            inp = int(row["input_tokens"] or 0)
            cached = int(row["cached_input_tokens"] or 0)
            tot = int(row["total_tokens"] or 0)
            nc = int(row["non_cached_tokens"] or 0)
            by_stage.append({
                "stage": canonical_stage(row["stage"]),
                "calls": calls,
                "tasks": int(row["tasks"] or 0),
                "input_tokens": inp,
                "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
                "cached_input_tokens": cached,
                "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                "output_tokens": int(row["output_tokens"] or 0),
                "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                "total_tokens": tot,
                "non_cached_tokens": nc,
                "avg_tokens_per_call": round(tot / calls) if calls > 0 else 0,
                "avg_non_cached_per_call": round(nc / calls) if calls > 0 else 0,
                "duration_sec": round(float(row["duration_sec"] or 0.0), 1),
                "cache_hit_rate": _cache_hit_rate(cached, inp),
                "share_pct": round(tot * 100.0 / total_tokens, 1) if total_tokens > 0 else 0.0,
                "non_cached_share_pct": round(nc * 100.0 / total_non_cached, 1) if total_non_cached > 0 else 0.0,
                "has_estimated": bool(row["has_estimated"]),
            })

        by_project: list[dict[str, Any]] = []
        for row in project_rows:
            tasks_cnt = int(row["tasks"] or 0)
            inp = int(row["input_tokens"] or 0)
            cached = int(row["cached_input_tokens"] or 0)
            tot = int(row["total_tokens"] or 0)
            nc = int(row["non_cached_tokens"] or 0)
            by_project.append({
                "project_id": str(row["project_id"] or "未归属"),
                "calls": int(row["calls"] or 0),
                "tasks": tasks_cnt,
                "input_tokens": inp,
                "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
                "cached_input_tokens": cached,
                "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                "output_tokens": int(row["output_tokens"] or 0),
                "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                "total_tokens": tot,
                "non_cached_tokens": nc,
                "avg_tokens_per_task": round(tot / tasks_cnt) if tasks_cnt > 0 else 0,
                "avg_non_cached_per_task": round(nc / tasks_cnt) if tasks_cnt > 0 else 0,
                "duration_sec": round(float(row["duration_sec"] or 0.0), 1),
                "cache_hit_rate": _cache_hit_rate(cached, inp),
                "has_estimated": bool(row["has_estimated"]),
            })

        top_tasks: list[dict[str, Any]] = []
        for row in top_task_rows:
            inp = int(row["input_tokens"] or 0)
            cached = int(row["cached_input_tokens"] or 0)
            rel_res: dict[str, Any] = {}
            if row["release_result_json"]:
                try:
                    parsed_rr = json.loads(row["release_result_json"])
                    if isinstance(parsed_rr, dict):
                        rel_res = parsed_rr
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            plan_rp: dict[str, Any] = {}
            if row["plan_json"]:
                try:
                    parsed_pl = json.loads(row["plan_json"])
                    if isinstance(parsed_pl, dict) and isinstance(parsed_pl.get("release_plan"), dict):
                        plan_rp = parsed_pl["release_plan"]
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            verify_obj = rel_res.get("verify") if isinstance(rel_res.get("verify"), dict) else None
            verify_passed = verify_obj.get("passed") if verify_obj is not None else None
            tid_str = str(row["task_id"])
            fallback_status = (
                "SCHEDULE"
                if tid_str.startswith("schedule-")
                else ("RELEASE_DESIGN" if tid_str.startswith("reldesign--") else "UNKNOWN")
            )
            top_tasks.append({
                "task_id": tid_str,
                "project_id": str(row["project_id"] or ""),
                "status": row["status"] or fallback_status,
                "tier": row["tier"],
                "request_text": str(row["request_text"] or ""),
                "pr_number": row["pr_number"],
                "updated_at": row["updated_at"],
                "merged_sha": row["merged_sha"],
                "release_status": row["release_status"],
                "release_recipe": rel_res.get("recipe") or plan_rp.get("recipe") or None,
                "release_verify_passed": verify_passed,
                "release_summary": str(rel_res.get("summary") or rel_res.get("error") or "")[:200] or None,
                "calls": int(row["calls"] or 0),
                "input_tokens": inp,
                "uncached_input_tokens": int(row["uncached_input_tokens"] or 0),
                "cached_input_tokens": cached,
                "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                "output_tokens": int(row["output_tokens"] or 0),
                "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "non_cached_tokens": int(row["non_cached_tokens"] or 0),
                "duration_sec": round(float(row["duration_sec"] or 0.0), 1),
                "cache_hit_rate": _cache_hit_rate(cached, inp),
                "has_estimated": bool(row["has_estimated"]),
            })

        return {
            "days": int(days) if days is not None and int(days) > 0 else "all",
            "summary": summary,
            "by_model": by_model,
            "by_stage": by_stage,
            "by_project": by_project,
            "top_tasks": top_tasks,
            "has_estimated": bool(summary["has_estimated"]),
        }

    def backfill_token_usage_from_logs(
        self,
        logs_dir: Path,
        *,
        force: bool = False,
    ) -> dict[str, int]:
        """One-time read-only scan of historical `.live.log` files into `token_usage`."""
        meta_key = "token_backfill_v1"
        if not force and self.get_meta(meta_key):
            return {"scanned": 0, "inserted": 0, "estimated": 0, "skipped": 0, "already_done": 1}

        from .runners import parse_live_log_usage

        logs_root = Path(logs_dir)
        if not logs_root.is_dir():
            self.set_meta(meta_key, _utc_now())
            return {"scanned": 0, "inserted": 0, "estimated": 0, "skipped": 0, "already_done": 0}

        # Index model/effort/duration hints from devflow.log if present
        log_by_file: dict[str, dict[str, Any]] = {}
        log_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        main_log = logs_root / "devflow.log"
        if main_log.is_file():
            try:
                for line in main_log.read_text(encoding="utf-8", errors="replace").splitlines():
                    m_start = re.search(
                        r"Starting (\S+) stage=(\S+) cli=(\S+) model=(\S+)(?: effort=(\S+))?.*?log=(\S+)",
                        line,
                    )
                    if m_start:
                        tid, stg, cli, mdl, eff, lpath = m_start.groups()
                        info = {"model": mdl, "effort": eff or "", "duration_sec": 0.0}
                        log_by_file[Path(lpath).name] = info
                        log_by_key[(tid, stg, cli)] = info
                        continue
                    m_fin = re.search(
                        r"Finished (\S+) stage=(\S+) cli=(\S+)(?: model=(\S+))?(?: effort=(\S+))? in ([0-9.]+)s",
                        line,
                    )
                    if m_fin:
                        tid, stg, cli, mdl, eff, dur = m_fin.groups()
                        entry = log_by_key.get((tid, stg, cli))
                        if entry is not None:
                            entry["duration_sec"] = float(dur)
                            if mdl and not entry.get("model"):
                                entry["model"] = mdl
                            if eff and not entry.get("effort"):
                                entry["effort"] = eff
            except OSError:
                pass

        fname_re = re.compile(r"^((?:\d{8}-)?\d{6})-(.+)-(agy|codex|claude)(?:-\d+)?\.live\.log$")
        sys_meta_re = re.compile(r"app-server\s+thread=\S+\s+model=(\S+)(?:\s+effort=(\S+))?")

        scanned = 0
        inserted = 0
        estimated = 0
        skipped = 0
        thread_baselines: dict[str, dict[str, int]] = {}

        # Gather all task dirs and process live logs chronologically
        candidates: list[tuple[float, str, str, Path]] = []
        for entry in sorted(logs_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            tid = entry.name
            for lf in entry.glob("*.live.log"):
                if not lf.is_file():
                    continue
                try:
                    mtime = lf.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, tid, lf.name, lf))

        candidates.sort(key=lambda item: (item[0], item[1], item[2]))

        # Cache task/schedule project_id lookups and event model hints
        project_cache: dict[str, str | None] = {}
        event_model_cache: dict[str, dict[str, tuple[str, str]]] = {}

        def _resolve_project(tid: str) -> str | None:
            if tid in project_cache:
                return project_cache[tid]
            task = self.get_task(tid)
            pid = task.project_id if task else None
            if not pid and tid.startswith("schedule-"):
                sched = self.get_schedule(tid.removeprefix("schedule-"))
                if sched:
                    pid = sched.get("project_id")
            project_cache[tid] = pid
            return pid

        def _resolve_event_model(tid: str, canon_stage: str) -> tuple[str, str]:
            if tid not in event_model_cache:
                mapping: dict[str, tuple[str, str]] = {}
                for ev in self.list_events(tid, limit=500):
                    raw_p = ev.get("payload_json")
                    if not raw_p:
                        continue
                    try:
                        parsed = json.loads(raw_p)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    meta = parsed.get("_meta")
                    if not isinstance(meta, dict) or not meta.get("model"):
                        continue
                    ev_kind = str(ev.get("kind") or "")
                    ev_stage = "plan_review" if ev_kind == "plan_review" else (
                        "triage" if ev_kind == "triaged" else canonical_stage(ev.get("stage"))
                    )
                    mapping[ev_stage] = (str(meta.get("model") or ""), str(meta.get("effort") or ""))
                event_model_cache[tid] = mapping
            return event_model_cache[tid].get(canon_stage, ("", ""))

        for mtime, tid, fname, lf in candidates:
            scanned += 1
            m_fn = fname_re.fullmatch(fname)
            if m_fn:
                _stamp, step_label, cli = m_fn.groups()
            else:
                # Best-effort inference
                stem = fname.removesuffix(".live.log")
                parts = stem.rsplit("-", 1)
                if len(parts) == 2 and parts[1] in {"agy", "codex", "claude"}:
                    step_label, cli = parts[0], parts[1]
                else:
                    skipped += 1
                    continue

            usage, parse_source = parse_live_log_usage(lf, cli, thread_baselines=thread_baselines)
            if usage.total_tokens <= 0:
                skipped += 1
                continue

            model = ""
            effort = ""
            duration_sec = 0.0
            try:
                with lf.open("r", encoding="utf-8", errors="replace") as fp:
                    for _ in range(10):
                        head_line = fp.readline()
                        if not head_line:
                            break
                        m_sys = sys_meta_re.search(head_line)
                        if m_sys:
                            model = m_sys.group(1)
                            effort = m_sys.group(2) or ""
                            break
            except OSError:
                pass

            hint = log_by_file.get(fname) or log_by_key.get((tid, step_label, cli))
            if hint:
                if not model and hint.get("model"):
                    model = str(hint["model"])
                if not effort and hint.get("effort"):
                    effort = str(hint["effort"])
                if hint.get("duration_sec"):
                    duration_sec = float(hint["duration_sec"])

            canon_stage = canonical_stage(step_label)
            if not model:
                ev_m, ev_e = _resolve_event_model(tid, canon_stage)
                model = ev_m or f"{cli}/unknown"
                if not effort:
                    effort = ev_e

            source = "backfill_estimated" if parse_source == "backfill_estimated" else "backfill"
            created_at = (
                datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if mtime > 0
                else _utc_now()
            )
            ok = self.record_token_usage(
                task_id=tid,
                project_id=_resolve_project(tid),
                stage=canon_stage,
                step_label=step_label,
                cli=cli,
                model=model,
                effort=effort or None,
                input_tokens=usage.input_tokens,
                uncached_input_tokens=usage.uncached_input_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                output_tokens=usage.output_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                total_tokens=usage.total_tokens,
                non_cached_tokens=usage.non_cached_tokens,
                duration_sec=duration_sec,
                status="ok",
                log_file=fname,
                source=source,
                created_at=created_at,
                upsert=False,
            )
            if ok:
                inserted += 1
                if source == "backfill_estimated":
                    estimated += 1
            else:
                skipped += 1

        self.set_meta(meta_key, _utc_now())
        return {
            "scanned": scanned,
            "inserted": inserted,
            "estimated": estimated,
            "skipped": skipped,
            "already_done": 0,
        }
