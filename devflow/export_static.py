"""Read-only static dashboard snapshot exporter for Cloudflare Pages."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any
import urllib.parse
import uuid

from .config import AppConfig, load_config
from .store import extract_tier_source
from .web import _model_metrics

EXIT_CHANGED = 0
EXIT_UNCHANGED = 3

MAX_ERROR_CHARS = 2000
MAX_PLAN_MD_BYTES = 60 * 1024
MAX_PLAN_MD_READ_BYTES = 256 * 1024
MAX_EVENTS_PER_TASK = 50
DEFAULT_TASK_LIMIT = 200

_SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_STATIC_DIR = Path(__file__).parent / "static"
_READONLY_DIR = _STATIC_DIR / "readonly"

EXPECTED_OUTPUT_FILES: tuple[str, ...] = (
    "_headers",
    "data.js",
    "favicon.svg",
    "index.html",
    "readonly.css",
    "readonly.js",
)

HEADERS_CONTENT = (
    "/*\n"
    "  X-Robots-Tag: noindex, nofollow\n"
    "  Cache-Control: private, no-store\n"
    "  X-Frame-Options: DENY\n"
    "  Referrer-Policy: no-referrer\n"
    "  Content-Security-Policy: default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'none'; frame-ancestors 'none'\n"
)

_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private key block (including truncated blocks without END marker)
    re.compile(
        r"-----BEGIN [^\n]*PRIVATE KEY-----(?:[\s\S]*?-----END [^\n]*PRIVATE KEY-----|[\s\S]*)"
    ),
    # OpenAI / Anthropic / similar sk- keys
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    # GitHub personal access tokens
    re.compile(r"(?:ghp_|github_pat_)[A-Za-z0-9_-]+"),
    # Slack bot/user tokens
    re.compile(r"xox[bp]-[A-Za-z0-9-]+"),
    # AWS access key IDs
    re.compile(r"AKIA[0-9A-Z]{16}"),
    # Generic credential key=value / key: value pairs
    re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key)\s*[:=]\s*\S+"),
)

_TASK_COLUMNS: tuple[str, ...] = (
    "id",
    "project_id",
    "status",
    "request_text",
    "preset",
    "tier",
    "tier_reason",
    "tier_history",
    "created_at",
    "updated_at",
    "pr_number",
    "pr_url",
    "rework_count",
    "dev_round",
    "last_question",
    "error_message",
    "plan_json",
)


@dataclass(frozen=True)
class ExportResult:
    changed: bool
    exit_code: int
    snapshot_version: str
    out_dir: Path
    task_count: int


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _candidate_home_paths(home_dir: str | None = None) -> list[str]:
    candidates: set[str] = set()
    if home_dir is not None:
        raw = str(home_dir).strip()
        if raw and raw != "/":
            candidates.add(raw.rstrip("/"))
    else:
        for path_str in (os.path.expanduser("~"), str(Path.home())):
            if path_str and path_str != "~" and path_str != "/":
                candidates.add(path_str.rstrip("/"))
                try:
                    resolved = str(Path(path_str).resolve()).rstrip("/")
                    if resolved and resolved != "/":
                        candidates.add(resolved)
                except OSError:
                    pass
    return sorted(candidates, key=len, reverse=True)


def sanitize_text(text: str, *, home_dir: str | None = None) -> str:
    """Redact common credential shapes and replace the running user's home path with ~."""
    if not text:
        return text
    cleaned = text
    for pattern in _REDACT_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    for home in _candidate_home_paths(home_dir):
        if home in cleaned:
            cleaned = cleaned.replace(home, "~")
    return cleaned


def sanitize_value(value: Any, *, home_dir: str | None = None) -> Any:
    """Recursively sanitize all strings inside a JSON-compatible data structure."""
    if isinstance(value, str):
        return sanitize_text(value, home_dir=home_dir)
    if isinstance(value, list):
        return [sanitize_value(item, home_dir=home_dir) for item in value]
    if isinstance(value, tuple):
        return [sanitize_value(item, home_dir=home_dir) for item in value]
    if isinstance(value, dict):
        return {
            (sanitize_text(k, home_dir=home_dir) if isinstance(k, str) else k): sanitize_value(
                v, home_dir=home_dir
            )
            for k, v in value.items()
        }
    return value


def truncate_chars(text: str | None, limit: int = MAX_ERROR_CHARS) -> str | None:
    if text is None:
        return None
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def truncate_utf8_bytes(text: str, max_bytes: int = MAX_PLAN_MD_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n\n…(已截断)"
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    head = raw[:budget].decode("utf-8", errors="ignore")
    return head + suffix


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    encoded_path = urllib.parse.quote(str(resolved), safe="/")
    uri = f"file:{encoded_path}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        # Probe read access (WAL DB in read-only directory may need immutable fallback)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        immutable_uri = f"file:{encoded_path}?mode=ro&immutable=1"
        conn = sqlite3.connect(immutable_uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn


class _ReadOnlyStoreAdapter:
    """Strictly read-only SQLite adapter for export-static and _model_metrics."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection | None:
        if not self.db_path.is_file():
            return None
        return _open_readonly_sqlite(self.db_path)

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None

    def task_status_counts(self) -> dict[str, int]:
        conn = self._connect()
        if conn is None:
            return {}
        try:
            if not self._table_exists(conn, "tasks"):
                return {}
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status ORDER BY status ASC"
            ).fetchall()
            return {str(r["status"]): int(r["count"]) for r in rows}
        finally:
            conn.close()

    def list_task_rows(self, limit: int) -> list[dict[str, Any]]:
        conn = self._connect()
        if conn is None:
            return []
        try:
            if not self._table_exists(conn, "tasks"):
                return []
            existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            selected = [col for col in _TASK_COLUMNS if col in existing]
            if not selected:
                return []
            sql = (
                f"SELECT {', '.join(selected)} FROM tasks "
                "ORDER BY created_at DESC, id DESC LIMIT ?"
            )
            rows = conn.execute(sql, (max(0, int(limit)),)).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = {col: row[col] for col in selected}
                item.setdefault("dev_round", 0)
                item.setdefault("rework_count", 0)
                result.append(item)
            return result
        finally:
            conn.close()

    def list_task_events(self, task_id: str, limit: int = MAX_EVENTS_PER_TASK) -> list[dict[str, Any]]:
        conn = self._connect()
        if conn is None:
            return []
        try:
            if not self._table_exists(conn, "events"):
                return []
            rows = conn.execute(
                "SELECT stage, kind, summary, created_at FROM events "
                "WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (task_id, max(1, int(limit))),
            ).fetchall()
            return [
                {
                    "stage": str(r["stage"] or ""),
                    "kind": str(r["kind"] or ""),
                    "summary": str(r["summary"] or ""),
                    "created_at": str(r["created_at"] or ""),
                }
                for r in reversed(rows)
            ]
        finally:
            conn.close()

    def list_recent_events(self, limit: int = 5000) -> list[dict[str, Any]]:
        """Used internally by web._model_metrics; never serialized directly to snapshot."""
        conn = self._connect()
        if conn is None:
            return []
        try:
            if not self._table_exists(conn, "events"):
                return []
            rows = conn.execute(
                "SELECT id, task_id, stage, kind, summary, payload_json, created_at "
                "FROM events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


class _ReadOnlyOrchProxy:
    def __init__(self, cfg: AppConfig, store: _ReadOnlyStoreAdapter) -> None:
        self.cfg = cfg
        self.store = store


def _extract_review(raw_review: Any) -> dict[str, Any] | None:
    if not isinstance(raw_review, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("status", "model", "effort", "summary", "reason", "revise_error"):
        val = raw_review.get(key)
        if val is not None and str(val) != "":
            out[key] = str(val)
    if "duration_sec" in raw_review and isinstance(raw_review["duration_sec"], (int, float)):
        out["duration_sec"] = round(float(raw_review["duration_sec"]), 3)
    if "revised" in raw_review:
        out["revised"] = bool(raw_review["revised"])
    raw_issues = raw_review.get("issues")
    if isinstance(raw_issues, list):
        issues: list[dict[str, str]] = []
        for item in raw_issues:
            if not isinstance(item, dict):
                continue
            cleaned_issue: dict[str, str] = {}
            for field in ("severity", "point", "evidence", "suggestion"):
                if item.get(field) is not None:
                    cleaned_issue[field] = str(item[field])
            if cleaned_issue:
                issues.append(cleaned_issue)
        out["issues"] = issues
    raw_responses = raw_review.get("responses")
    if isinstance(raw_responses, list):
        out["responses"] = [str(r) for r in raw_responses if r is not None]
    return out or None


def _extract_plan_summary(plan_json: str | None) -> dict[str, Any] | None:
    if not plan_json:
        return None
    try:
        parsed = json.loads(plan_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    out: dict[str, Any] = {
        "title": str(parsed["title"]) if parsed.get("title") is not None else "",
        "summary": str(parsed["summary"]) if parsed.get("summary") is not None else "",
    }
    review = _extract_review(parsed.get("_review"))
    if review is not None:
        out["_review"] = review
    return out


def _read_plan_md(logs_dir: Path, task_id: str, *, home_dir: str | None = None) -> str:
    if not _SAFE_TASK_ID.fullmatch(task_id):
        return ""
    try:
        logs_root = logs_dir.resolve()
        plan_path = (logs_root / task_id / "plan.md").resolve()
    except OSError:
        return ""
    if logs_root not in plan_path.parents or not plan_path.is_file():
        return ""
    try:
        with plan_path.open("rb") as fh:
            raw = fh.read(MAX_PLAN_MD_READ_BYTES)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    cleaned = sanitize_text(text, home_dir=home_dir)
    return truncate_utf8_bytes(cleaned, MAX_PLAN_MD_BYTES)


def _compute_snapshot_version(body: dict[str, Any]) -> str:
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_empty_snapshot(*, generated_at: str | None = None) -> dict[str, Any]:
    """Build a placeholder snapshot with no tasks, projects, or metrics."""
    body: dict[str, Any] = {
        "counts": {},
        "projects": [],
        "tasks": [],
        "model_health": {},
    }
    return {
        "generated_at": generated_at or _utc_now(),
        "snapshot_version": _compute_snapshot_version(body),
        **body,
    }


def build_snapshot(
    cfg: AppConfig,
    *,
    limit: int = DEFAULT_TASK_LIMIT,
    generated_at: str | None = None,
    home_dir: str | None = None,
) -> dict[str, Any]:
    """Build a sanitized, allow-listed read-only snapshot from config + state.db."""
    store = _ReadOnlyStoreAdapter(cfg.db_path)
    counts = store.task_status_counts()

    projects = [
        {
            "id": p.id,
            "label": p.label,
            "repository": p.repository,
            "default_branch": p.default_branch,
        }
        for p in sorted(cfg.projects.values(), key=lambda item: item.id)
    ]

    task_rows = store.list_task_rows(limit=max(0, int(limit)))
    tasks: list[dict[str, Any]] = []
    for row in task_rows:
        task_id = str(row["id"])
        raw_err = row.get("error_message")
        sanitized_err = (
            truncate_chars(sanitize_text(str(raw_err), home_dir=home_dir), MAX_ERROR_CHARS)
            if raw_err is not None
            else None
        )
        plan_obj = _extract_plan_summary(row.get("plan_json"))
        plan_md = _read_plan_md(cfg.logs_dir, task_id, home_dir=home_dir)
        events = store.list_task_events(task_id, limit=MAX_EVENTS_PER_TASK)

        item: dict[str, Any] = {
            "id": task_id,
            "project_id": row.get("project_id"),
            "status": str(row.get("status") or ""),
            "request_text": str(row.get("request_text") or ""),
            "preset": row.get("preset"),
            "tier": str(row["tier"]) if row.get("tier") is not None else None,
            "tier_reason": str(row["tier_reason"]) if row.get("tier_reason") is not None else None,
            "tier_source": extract_tier_source(row.get("tier_history")),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
            "pr_number": int(row["pr_number"]) if row.get("pr_number") is not None else None,
            "pr_url": str(row["pr_url"]) if row.get("pr_url") is not None else None,
            "rework_count": int(row.get("rework_count") or 0),
            "dev_round": int(row.get("dev_round") or 0),
            "last_question": str(row["last_question"]) if row.get("last_question") is not None else None,
            "error_message": sanitized_err,
            "plan_md": plan_md,
            "plan": plan_obj,
            "events": events,
        }
        tasks.append(item)

    raw_metrics = _model_metrics(_ReadOnlyOrchProxy(cfg, store), cfg)
    model_health: dict[str, dict[str, int]] = {}
    for model_name in sorted(raw_metrics.keys()):
        counters = raw_metrics[model_name]
        if not isinstance(counters, dict):
            continue
        model_health[str(model_name)] = {
            key: int(counters.get(key, 0))
            for key in ("starts", "completions", "capacity_hits", "resumes", "failovers")
        }

    body: dict[str, Any] = sanitize_value(
        {
            "counts": counts,
            "projects": projects,
            "tasks": tasks,
            "model_health": model_health,
        },
        home_dir=home_dir,
    )
    return {
        "generated_at": generated_at or _utc_now(),
        "snapshot_version": _compute_snapshot_version(body),
        **body,
    }


def serialize_snapshot_js(snapshot: dict[str, Any]) -> str:
    """Serialize snapshot dict as window.DEVFLOW_SNAPSHOT = {...}; with </script> escaped."""
    encoded = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    encoded = (
        encoded.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return f"window.DEVFLOW_SNAPSHOT = {encoded};\n"


def parse_snapshot_js(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    prefix = "window.DEVFLOW_SNAPSHOT"
    if not text.startswith(prefix):
        return None
    eq_idx = text.find("=")
    if eq_idx < 0:
        return None
    payload = text[eq_idx + 1 :].strip()
    if payload.endswith(";"):
        payload = payload[:-1].strip()
    try:
        data = json.loads(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_existing_snapshot_version(out_dir: Path) -> str | None:
    data_js = out_dir / "data.js"
    if not data_js.is_file():
        return None
    try:
        parsed = parse_snapshot_js(data_js.read_text(encoding="utf-8"))
    except OSError:
        return None
    if not parsed:
        return None
    version = parsed.get("snapshot_version")
    return str(version) if isinstance(version, str) and version else None


def _out_dir_has_expected_files(out_dir: Path) -> bool:
    if not out_dir.is_dir() or out_dir.is_symlink():
        return False
    try:
        entries = list(out_dir.iterdir())
    except OSError:
        return False
    if any(not p.is_file() or p.is_symlink() for p in entries):
        return False
    actual = sorted(p.name for p in entries)
    return tuple(actual) == EXPECTED_OUTPUT_FILES


def _write_staged_bundle(stage_dir: Path, data_js_content: str) -> None:
    sources = {
        "index.html": _READONLY_DIR / "index.html",
        "readonly.css": _READONLY_DIR / "readonly.css",
        "readonly.js": _READONLY_DIR / "readonly.js",
        "favicon.svg": _STATIC_DIR / "favicon.svg",
    }
    for name, src in sources.items():
        if not src.is_file():
            raise FileNotFoundError(f"Missing readonly static asset: {src}")
        shutil.copyfile(src, stage_dir / name)

    (stage_dir / "data.js").write_text(data_js_content, encoding="utf-8")
    (stage_dir / "_headers").write_text(HEADERS_CONTENT, encoding="utf-8")

    actual = tuple(sorted(p.name for p in stage_dir.iterdir()))
    if actual != EXPECTED_OUTPUT_FILES:
        raise RuntimeError(f"Unexpected staged output files: {actual!r} != {EXPECTED_OUTPUT_FILES!r}")


def _atomic_replace_dir(stage_dir: Path, out_dir: Path) -> None:
    if not out_dir.exists():
        os.rename(stage_dir, out_dir)
        return
    if not out_dir.is_dir() or out_dir.is_symlink():
        raise ValueError(f"Output path exists and is not a directory: {out_dir}")
    backup_dir = out_dir.parent / f".{out_dir.name}.bak-{uuid.uuid4().hex[:8]}"
    os.rename(out_dir, backup_dir)
    try:
        os.rename(stage_dir, out_dir)
    except Exception:
        if not out_dir.exists() and backup_dir.exists():
            try:
                os.rename(backup_dir, out_dir)
            except OSError:
                pass
        raise
    shutil.rmtree(backup_dir, ignore_errors=True)


def export_static_snapshot(
    *,
    cfg: AppConfig | None,
    out_dir: str | Path,
    limit: int = DEFAULT_TASK_LIMIT,
    empty: bool = False,
    generated_at: str | None = None,
    home_dir: str | None = None,
) -> ExportResult:
    """Export read-only static dashboard bundle atomically; returns exit code 3 if unchanged."""
    target_dir = Path(out_dir).expanduser().resolve()
    if empty:
        snapshot = build_empty_snapshot(generated_at=generated_at)
    else:
        if cfg is None:
            raise ValueError("AppConfig is required unless empty=True")
        snapshot = build_snapshot(cfg, limit=limit, generated_at=generated_at, home_dir=home_dir)

    version = str(snapshot["snapshot_version"])
    if _out_dir_has_expected_files(target_dir) and read_existing_snapshot_version(target_dir) == version:
        return ExportResult(
            changed=False,
            exit_code=EXIT_UNCHANGED,
            snapshot_version=version,
            out_dir=target_dir,
            task_count=len(snapshot.get("tasks") or []),
        )

    data_js_content = serialize_snapshot_js(snapshot)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=f".{target_dir.name}.tmp-", dir=str(target_dir.parent)))
    try:
        _write_staged_bundle(stage_dir, data_js_content)
        _atomic_replace_dir(stage_dir, target_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return ExportResult(
        changed=True,
        exit_code=EXIT_CHANGED,
        snapshot_version=version,
        out_dir=target_dir,
        task_count=len(snapshot.get("tasks") or []),
    )


def run_export_cli(
    *,
    config_path: str | Path,
    out_dir: str | Path,
    limit: int = DEFAULT_TASK_LIMIT,
    empty: bool = False,
) -> int:
    cfg: AppConfig | None = None
    if not empty:
        cfg = load_config(config_path)
    result = export_static_snapshot(cfg=cfg, out_dir=out_dir, limit=limit, empty=empty)
    if not result.changed:
        print(f"Snapshot unchanged ({result.snapshot_version}): {result.out_dir}")
        return EXIT_UNCHANGED
    print(f"Exported {result.task_count} tasks ({result.snapshot_version}) -> {result.out_dir}")
    return EXIT_CHANGED
