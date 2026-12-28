"""Embedded zero-dependency HTTP console and JSON API."""
from __future__ import annotations

import hmac
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
import uuid

from .config import effective_access, is_access_conflict, required_access_for_role
from .feishu import IncomingMessage
from .github_issues import IssueResyncConflictError, IssueResyncRejectedError, IssueSyncRunner
from .project_admin import delete_project, probe_github_repo, reload_config_into, save_project, save_role_config, save_bot_config, delete_bot_config
from .prompts import compose_task_request_text
from .workflows import (
    EXECUTABLE_WORKFLOWS,
    delete_workflow,
    save_workflow,
    workflow_execution_label,
    workflow_execution_status,
)
from .safe_files import (
    InvalidFileTargetError,
    PathBoundaryError,
    is_useful_log_line,
    list_task_log_files,
    read_log_page,
    resolve_safe_file,
)
from .scheduler import ScheduleRunner, detect_host_timezone, validate_cron
from .git_ops import inspect_task_diff, prune_worktrees, remove_worktree, verify_project_baseline
from .store import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    TRIVIAL_ACK_WORDS,
    TaskStateConflictError,
    allowed_resume_stages_for_task,
    canonical_stage,
)

_SAFE = re.compile(r"^[A-Za-z0-9_.-]+$")
_POOL_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024
_SCHEDULE_PRESET_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_STATIC_TEXT = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}
_FONT_RE = re.compile(r"fonts/[a-z0-9-]{1,80}\.woff2")
_HOST_FORBIDDEN_CHARS = set("/\\?#@ \t\r\n")


def _extract_host_parts(raw_host: str | None) -> tuple[str, int | None] | None:
    """Parse an HTTP Host header into (lowercase hostname, optional port) or None if invalid."""
    if not raw_host:
        return None
    text = raw_host.strip()
    if not text or any(ch in _HOST_FORBIDDEN_CHARS for ch in text):
        return None
    if text.startswith("["):
        m = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", text)
        if not m:
            return None
        inner = m.group(1)
        port_s = m.group(2)
        try:
            ipaddress.ip_address(inner.split("%", 1)[0])
        except ValueError:
            return None
        port = int(port_s) if port_s else None
        if port is not None and not (1 <= port <= 65535):
            return None
        return inner.lower(), port
    if text.count(":") > 1:
        try:
            ipaddress.ip_address(text.split("%", 1)[0])
        except ValueError:
            return None
        return text.lower(), None
    if ":" in text:
        host, port_s = text.rsplit(":", 1)
        if not host or not port_s.isdigit():
            return None
        port = int(port_s)
        if not (1 <= port <= 65535):
            return None
        return host.lower(), port
    return text.lower(), None


def _normalize_origin(raw_origin: str | None) -> str | None:
    """Normalize an HTTP(S) origin or URL to scheme://host[:non-default-port]."""
    if not raw_origin:
        return None
    text = raw_origin.strip()
    if not text or text.lower() == "null":
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    parts = _extract_host_parts(parsed.netloc)
    if parts is None:
        return None
    hostname, port = parts
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_display}:{port}" if port is not None else f"{scheme}://{host_display}"


def _configured_allowed_hosts(cfg) -> set[str]:
    """Collect configured domain/host allowlist from public_url, allowed_origins, and allowed_hosts."""
    allowed: set[str] = set()
    for url in (cfg.web.public_url, *(cfg.web.allowed_origins or ())):
        if not url or not str(url).strip():
            continue
        norm = _normalize_origin(str(url))
        if norm:
            parts = _extract_host_parts(urlparse(norm).netloc)
            if parts:
                allowed.add(parts[0])
    for entry in (cfg.web.allowed_hosts or ()):
        text = str(entry).strip()
        if not text:
            continue
        if "://" in text:
            norm = _normalize_origin(text)
            if norm:
                parts = _extract_host_parts(urlparse(norm).netloc)
                if parts:
                    allowed.add(parts[0])
        else:
            parts = _extract_host_parts(text)
            if parts:
                allowed.add(parts[0])
    return allowed


def _is_host_allowed(raw_host: str | None, cfg) -> bool:
    parts = _extract_host_parts(raw_host)
    if parts is None:
        return False
    hostname, _ = parts
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
        return True
    except ValueError:
        pass
    return hostname in _configured_allowed_hosts(cfg)


def _allowed_origins_for_request(raw_host: str | None, cfg) -> set[str]:
    allowed: set[str] = set()
    parts = _extract_host_parts(raw_host)
    if parts is not None:
        hostname, port = parts
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        host_with_port = f"{host_display}:{port}" if port is not None else host_display
        for scheme in ("http", "https"):
            norm = _normalize_origin(f"{scheme}://{host_with_port}")
            if norm:
                allowed.add(norm)
    for url in (cfg.web.public_url, *(cfg.web.allowed_origins or ())):
        if url and str(url).strip():
            norm = _normalize_origin(str(url))
            if norm:
                allowed.add(norm)
    return allowed


def _json_default(value):
    if isinstance(value, Path): return str(value)
    return str(value)


_EMPTY_TOKEN_SUMMARY = {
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


def _ensure_token_backfill(orch, cfg) -> None:
    store = getattr(orch, "store", None)
    if store is None or not hasattr(store, "backfill_token_usage_from_logs"):
        return
    if getattr(store, "_token_backfill_checked", False):
        return
    try:
        store.backfill_token_usage_from_logs(cfg.logs_dir)
        setattr(store, "_token_backfill_checked", True)
    except Exception:
        pass


def _configured_model_list(cfg) -> list[str]:
    models: list[str] = []
    seen: set[str] = set()
    for role_cfg in cfg.roles.values():
        for m in (role_cfg.model, *(fb.model for fb in role_cfg.fallback)):
            if m and m not in seen:
                seen.add(m)
                models.append(m)
    return models


def _classify_intervention_reason(t) -> str | None:
    if t.status == "AWAITING_GO":
        return "待确认方案"
    if t.status == "AWAITING_RELEASE":
        return "待确认发布"
    if t.status != "NEEDS_USER":
        return None
    q = str(t.last_question or "").lower()
    if "重启" in q or "中断" in q:
        return "服务重启中断"
    if any(k in q for k in ("429", "限流", "配额", "满载", "capacity")):
        return "限流/配额暂停"
    if "rebase" in q or "冲突" in q:
        return "合并冲突待处理"
    if any(k in q for k in ("熔断", "返工上限", "无进展", "重复改动")):
        return "触发熔断待指示"
    ps = str(t.paused_stage or "").strip().upper()
    return {
        "PLANNING": "规划待澄清",
        "DEVELOPING": "开发阻塞待确认",
        "AUDITING": "审计待拍板",
        "RELEASING": "发布验收待确认",
    }.get(ps, "需要人工介入")


def _first_line(text: str | None, max_chars: int = 140) -> str | None:
    for line in str(text or "").splitlines():
        s = line.strip()
        if s:
            return s[:max_chars] + ("…" if len(s) > max_chars else "")
    return None


def _task_dict(t, cfg, *, token_totals=None, runtime_hint=None, live_activity=None, can_resync_issue=False, include_detail=False):
    d = {k: getattr(t, k) for k in t.__dataclass_fields__}
    for raw_col in ("audit_review_json", "release_review_json", "test_runs_json"):
        d.pop(raw_col, None)
    d["plan"] = t.plan; d["last_review"] = t.last_review; d["user_notes"] = t.user_notes
    d["release_result"] = t.release_result
    d["release_plan"] = (t.plan or {}).get("release_plan") if isinstance(t.plan, dict) else None
    d["allowed_resume_stages"] = allowed_resume_stages_for_task(t, cfg.projects)
    if include_detail:
        d["audit_review"] = t.audit_review
        d["release_review"] = t.release_review
        d["test_runs"] = t.test_runs
    d["tier_source"] = t.tier_source
    d["display_title"] = t.display_title
    d["conflict_rework_count"] = int(getattr(t, "conflict_rework_count", 0) or 0)
    is_dev_queued = bool(getattr(t, "is_dev_queued", False)) or (
        t.status == "QUEUED"
        and (
            str(t.paused_stage or "").strip().upper() == "DEVELOPING"
            or bool((t.plan_json or "").strip())
        )
    )
    d["queue_kind"] = "dev" if is_dev_queued else ("plan" if t.status == "QUEUED" else None)
    proj_cfg = cfg.projects.get(t.project_id or "") if t.project_id else None
    holds_dev_slot = bool(
        proj_cfg is not None
        and int(getattr(proj_cfg, "max_dev_concurrency", 0) or 0) > 0
        and not (t.merged_sha and str(t.merged_sha).strip())
        and t.status == "NEEDS_USER"
        and str(t.paused_stage or "").strip().upper() in {"DEVELOPING", "AUDITING", "RELEASING"}
    )
    d["holds_dev_slot"] = holds_dev_slot
    task_log_dir = cfg.logs_dir / t.id
    try:
        d["has_plan_md"] = resolve_safe_file(
            task_log_dir, "plan.md", outer_root=cfg.logs_dir, allowed_names=("plan.md",)
        ) is not None
    except (PathBoundaryError, InvalidFileTargetError):
        d["has_plan_md"] = False
    try:
        logs = list_task_log_files(task_log_dir, logs_root=cfg.logs_dir, live_only=False)
    except (PathBoundaryError, InvalidFileTargetError):
        logs = []
    d["latest_log_file"] = logs[-1].name if logs else None
    summary = dict(_EMPTY_TOKEN_SUMMARY)
    if isinstance(token_totals, dict):
        summary.update(token_totals)
    d["total_tokens"] = int(summary["total_tokens"])
    d["non_cached_tokens"] = int(summary["non_cached_tokens"])
    d["token_summary"] = summary

    is_active = t.status in ACTIVE_STATES
    live = live_activity if (is_active and isinstance(live_activity, dict)) else None
    hint = runtime_hint if isinstance(runtime_hint, dict) else {}

    if live and live.get("stage"):
        current_stage = live["stage"]
        current_step_label = live.get("step_label") or current_stage
    elif t.status == "QUEUED":
        current_stage = "dev_queued" if is_dev_queued else "queued"
        current_step_label = current_stage
    elif t.status == "AWAITING_GO":
        current_stage = "plan"
        current_step_label = "plan"
    elif t.status == "AWAITING_RELEASE":
        current_stage = "release"
        current_step_label = "awaiting_release"
    elif t.status == "RELEASE_FAILED":
        current_stage = "release"
        current_step_label = "release_failed"
    elif t.status == "NEEDS_USER" and t.paused_stage:
        current_stage = canonical_stage(t.paused_stage)
        current_step_label = current_stage
    elif is_active:
        current_stage = canonical_stage(t.status)
        current_step_label = current_stage
    elif hint.get("stage"):
        current_stage = hint["stage"]
        current_step_label = hint.get("step_label") or current_stage
    else:
        current_stage = None
        current_step_label = None

    if live and live.get("model"):
        current_model = live.get("model")
        current_cli = live.get("cli")
        current_effort = live.get("effort")
    elif hint.get("model"):
        current_model = hint.get("model")
        current_cli = hint.get("cli")
        current_effort = hint.get("effort")
    else:
        current_model = None
        current_cli = None
        current_effort = None

    if live and live.get("activity"):
        current_activity = str(live["activity"])
        last_activity_at = live.get("updated_at") or live.get("started_at") or t.updated_at
    elif t.status == "QUEUED":
        current_activity = "排队等待项目开发并发槽位" if is_dev_queued else "排队等待规划并发槽位"
        last_activity_at = hint.get("last_event_at") or t.updated_at
    elif t.status == "AWAITING_GO":
        current_activity = "方案已就绪，等待确认开工"
        last_activity_at = hint.get("last_event_at") or t.updated_at
    elif t.status == "AWAITING_RELEASE":
        current_activity = "代码已合并，等待人工确认发布"
        last_activity_at = hint.get("last_event_at") or t.updated_at
    elif t.status == "RELEASE_FAILED":
        current_activity = _first_line(t.error_message) or "代码已合并，发布失败（可重试）"
        last_activity_at = t.finished_at or hint.get("last_event_at") or t.updated_at
    elif t.status == "NEEDS_USER":
        base_act = _first_line(t.last_question) or "等待人工指示"
        current_activity = (
            f"{base_act}（暂停中仍占用项目开发槽位，回复继续或 cancel 释放）"
            if holds_dev_slot
            else base_act
        )
        last_activity_at = hint.get("last_event_at") or t.updated_at
    elif t.status in {"FAILED", "CANCELLED"}:
        current_activity = _first_line(t.error_message) or hint.get("last_event_summary") or None
        last_activity_at = t.finished_at or hint.get("last_event_at") or t.updated_at
    elif t.status == "DONE":
        current_activity = hint.get("last_event_summary") or "已完成交付"
        last_activity_at = t.finished_at or hint.get("last_event_at") or t.updated_at
    else:
        current_activity = hint.get("last_event_summary") or None
        last_activity_at = hint.get("last_event_at") or t.updated_at

    tu_dur = float(summary.get("duration_sec") or 0.0)
    ev_dur = float(hint.get("event_duration_sec") or 0.0)
    persisted_dur = round(tu_dur if tu_dur > 0 else ev_dur, 1)
    if live and live.get("started_at"):
        live_started_at = str(live["started_at"])
        live_elapsed = float(live.get("elapsed_sec") or 0.0)
        elapsed_sec: float | None = round(persisted_dur + live_elapsed, 1)
    else:
        live_started_at = None
        elapsed_sec = persisted_dur if persisted_dur > 0 else None

    d["current_stage"] = current_stage
    d["current_step_label"] = current_step_label
    d["current_model"] = current_model
    d["current_cli"] = current_cli
    d["current_effort"] = current_effort
    d["current_activity"] = current_activity
    d["last_activity_at"] = last_activity_at
    d["base_elapsed_sec"] = persisted_dur
    d["elapsed_sec"] = elapsed_sec
    d["live_started_at"] = live_started_at
    d["needs_intervention"] = t.status in {"AWAITING_GO", "AWAITING_RELEASE", "NEEDS_USER"}
    d["intervention_reason"] = _classify_intervention_reason(t)
    d["can_resync_issue"] = bool(can_resync_issue)
    return d

def _fallback_dict(x):
    return {
        "cli": x.cli,
        "model": x.model,
        "effort": x.effort,
        "timeout_sec": x.timeout_sec,
        "idle_timeout_sec": x.idle_timeout_sec,
        "heartbeat_sec": x.heartbeat_sec,
        "service_tier": x.service_tier,
        "name": x.name,
        "description": x.description,
        "system_prompt": x.system_prompt,
        "mode": x.mode,
    }


def _bot_dict(bot_id, v, has_binding=False):
    req_access = required_access_for_role(bot_id, fallback_mode=v.mode)
    eff_access = effective_access(bot_id, v.mode)
    conflict = is_access_conflict(bot_id, v.mode)
    return {
        "id": bot_id,
        "role": bot_id,
        "name": v.display_name,
        "description": v.description,
        "system_prompt": v.system_prompt,
        "mode": v.mode,
        "required_access": req_access,
        "effective_access": eff_access,
        "access_conflict": conflict,
        "cli": v.cli,
        "model": v.model,
        "effort": v.effort,
        "timeout_sec": v.timeout_sec,
        "idle_timeout_sec": v.idle_timeout_sec,
        "heartbeat_sec": v.heartbeat_sec,
        "service_tier": v.service_tier,
        "fallback": [_fallback_dict(x) for x in v.fallback],
        "has_feishu_binding": bool(has_binding),
    }


def _validate_schedule_fields(cfg, body: dict, existing: dict | None = None) -> tuple[str | None, str | None]:
    if "project_id" in body:
        raw_pid = body.get("project_id")
        if raw_pid is None or (isinstance(raw_pid, str) and not raw_pid.strip()):
            project_id = None
        elif not isinstance(raw_pid, str):
            raise ValueError("invalid project_id")
        else:
            project_id = raw_pid.strip()
            if project_id not in cfg.projects:
                raise ValueError(f"unknown project_id: {project_id}")
    else:
        project_id = existing.get("project_id") if isinstance(existing, dict) else None

    if "preset" in body:
        raw_preset = body.get("preset")
        if raw_preset is None or (isinstance(raw_preset, str) and not raw_preset.strip()):
            preset = None
        elif not isinstance(raw_preset, str):
            raise ValueError("invalid preset")
        else:
            preset = raw_preset.strip()
            if not _SCHEDULE_PRESET_RE.fullmatch(preset):
                raise ValueError("invalid preset")
    else:
        preset = existing.get("preset") if isinstance(existing, dict) else None

    return project_id, preset

def _workflow_dict(w):
    exec_status = workflow_execution_status(w.id, {w.id: w})
    return {
        "id": w.id,
        "name": w.name,
        "description": w.description,
        "builtin": w.builtin,
        "executable": exec_status == "executable",
        "execution_status": exec_status,
        "execution_label": workflow_execution_label(exec_status),
        "steps": [
            {
                "id": s.id,
                "kind": s.kind,
                "bot_id": s.bot_id,
                "description": s.description,
                "max_loops": s.max_loops,
                "on_reject": s.on_reject,
            }
            for s in w.steps
        ],
    }


_BOARD_TASK_KEYS = (
    "id", "title", "display_title", "status", "paused_stage", "project_id", "project_locked",
    "created_at", "updated_at", "finished_at", "request_text", "pr_number",
    "pr_url", "issue_number", "issue_url", "can_resync_issue", "has_plan_md", "latest_log_file", "last_question", "error_message",
    "release_text", "merged_sha", "release_status", "release_plan", "release_result",
    "rework_count", "conflict_rework_count", "queue_kind", "holds_dev_slot", "tier", "tier_reason", "tier_source",
    "total_tokens", "non_cached_tokens", "token_summary",
    "current_stage", "current_step_label", "current_model", "current_cli", "current_effort",
    "current_activity", "last_activity_at", "base_elapsed_sec", "elapsed_sec", "live_started_at",
    "needs_intervention", "intervention_reason",
)


def _strip_volatile_elapsed(items: list[dict]) -> list[dict]:
    """Exclude continuously ticking `elapsed_sec` from version hash so ?since= remains stable."""
    return [{k: v for k, v in item.items() if k != "elapsed_sec"} for item in items]


def _board_payload(orch, cfg, *, limit=120, project_id=None, since=None):
    _ensure_token_backfill(orch, cfg)
    counts = orch.store.task_status_counts(project_id=project_id)
    active_statuses = ("PLANNING", "DEVELOPING", "AUDITING", "RELEASING")
    non_terminal_statuses = ("QUEUED", "PLANNING", "AWAITING_GO", "DEVELOPING", "AUDITING", "RELEASING", "AWAITING_RELEASE", "NEEDS_USER")
    terminal_statuses = ("DONE", "FAILED", "CANCELLED", "RELEASE_FAILED")
    projects = [{"id": p.id, "label": p.label} for p in orch.cfg.projects.values()]

    tasks = orch.store.list_tasks(limit, project_id=project_id)
    active_objs, _ = orch.store.query_tasks(
        project_id=project_id,
        statuses=list(non_terminal_statuses),
        sort="updated_at",
        order="desc",
        limit=200,
        offset=0,
    )
    recent_term_objs, terminal_total = orch.store.query_tasks(
        project_id=project_id,
        statuses=list(terminal_statuses),
        sort="finished_at",
        order="desc",
        limit=5,
        offset=0,
    )

    all_ids: list[str] = []
    seen_ids: set[str] = set()
    for t in (*tasks, *active_objs, *recent_term_objs):
        if t.id not in seen_ids:
            seen_ids.add(t.id)
            all_ids.append(t.id)

    tok_map = orch.store.get_tasks_token_totals(all_ids) if hasattr(orch.store, "get_tasks_token_totals") else {}
    hints_map = orch.store.get_tasks_latest_runtime_hints(all_ids) if hasattr(orch.store, "get_tasks_latest_runtime_hints") else {}
    live_map = orch.registry.snapshot_activities() if hasattr(orch, "registry") and hasattr(orch.registry, "snapshot_activities") else {}
    resyncable_ids, _ = orch.store.resyncable_issue_snapshot(project_id=project_id) if hasattr(orch.store, "resyncable_issue_snapshot") else (set(), {})

    def _project(task_obj) -> dict:
        full = _task_dict(
            task_obj,
            cfg,
            token_totals=tok_map.get(task_obj.id),
            runtime_hint=hints_map.get(task_obj.id),
            live_activity=live_map.get(task_obj.id),
            can_resync_issue=(task_obj.id in resyncable_ids),
        )
        return {k: full.get(k) for k in _BOARD_TASK_KEYS}

    cache: dict[str, dict] = {}
    for t in (*tasks, *active_objs, *recent_term_objs):
        if t.id not in cache:
            cache[t.id] = _project(t)

    task_summary = [cache[t.id] for t in tasks]
    active_items = [cache[t.id] for t in active_objs]
    recent_terminal = [cache[t.id] for t in recent_term_objs]
    active_tasks = sum(counts.get(s, 0) for s in active_statuses)
    queued_tasks = counts.get("QUEUED", 0)
    attention_tasks = counts.get("AWAITING_GO", 0) + counts.get("AWAITING_RELEASE", 0) + counts.get("NEEDS_USER", 0)

    summary = {
        "counts": counts,
        "active_tasks": active_tasks,
        "queued_tasks": queued_tasks,
        "attention_tasks": attention_tasks,
        "terminal_total": terminal_total,
        "project_count": len(projects),
        "schedule_count": orch.store.schedule_count(),
        "projects": projects,
        "tasks": task_summary,
        "active_items": active_items,
        "recent_terminal": recent_terminal,
        "event_id": orch.store.latest_event_id(),
        "project_id": project_id,
        "limit": limit,
    }
    hash_input = {
        **summary,
        "tasks": _strip_volatile_elapsed(task_summary),
        "active_items": _strip_volatile_elapsed(active_items),
        "recent_terminal": _strip_volatile_elapsed(recent_terminal),
    }
    version = hashlib.sha256(json.dumps(hash_input, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()[:16]
    if since and since == version:
        return {"unchanged": True, "version": version, "active_tasks": active_tasks, "queued_tasks": queued_tasks}
    return {**summary, "version": version, "unchanged": False}


def _token(cfg):
    p = cfg.web_token_path; p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists() or not p.read_text(encoding="utf-8").strip():
        p.write_text(secrets.token_urlsafe(32), encoding="utf-8"); os.chmod(p, 0o600)
    else:
        os.chmod(p, 0o600)
    return p.read_text(encoding="utf-8").strip()


def _lan_urls(host, port):
    urls = [f"http://127.0.0.1:{port}"]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close()
        urls.append(f"http://{ip}:{port}")
    except OSError: pass
    return urls


def resolve_web_base_url(cfg) -> str:
    """Resolve the base URL used in user-facing links."""
    if cfg.web.public_url.strip():
        return cfg.web.public_url.rstrip("/")
    urls = _lan_urls(cfg.web.host, cfg.web.port)
    for url in urls:
        if "127.0.0.1" not in url and "localhost" not in url:
            return url.rstrip("/")
    return f"http://127.0.0.1:{cfg.web.port}"


def task_web_url(cfg, task_id: str, sub: str = "plan") -> str:
    return f"{resolve_web_base_url(cfg)}/?task={task_id}&sub={sub}"


def _model_metrics(orch, cfg) -> dict:
    """Aggregate model usage from current configuration, bounded tail logs, and event metadata."""
    def blank() -> dict[str, int]:
        return {
            "starts": 0,
            "completions": 0,
            "capacity_hits": 0,
            "rate_limit_hits": 0,
            "resumes": 0,
            "failovers": 0,
        }

    metrics: dict[str, dict[str, int]] = {}
    for role_cfg in orch.cfg.roles.values():
        metrics.setdefault(role_cfg.model, blank())
        for fb in role_cfg.fallback:
            metrics.setdefault(fb.model, blank())
    active: dict[tuple[str, str], str] = {}
    log_completions = 0
    log_file = cfg.logs_dir / "devflow.log"
    max_log_bytes = 4 * 1024 * 1024
    if log_file.is_file():
        try:
            with log_file.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                truncated_head = size > max_log_bytes
                if truncated_head:
                    fh.seek(-max_log_bytes, os.SEEK_END)
                else:
                    fh.seek(0)
                raw_bytes = fh.read(max_log_bytes)
            lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            if truncated_head and lines:
                lines = lines[1:]
            lines = lines[-20000:]
            for line in lines:
                m = re.search(r"Starting (\S+) stage=(\S+) cli=(\S+) model=(\S+)", line)
                if m:
                    task_id, stage, _cli, model = m.groups()
                    metrics.setdefault(model, blank())
                    active[(task_id, stage)] = model
                    continuation = bool(
                        re.search(r"^(?:plan|release)-r\d+$", stage)
                        or re.search(r"^(?:dev|audit)-r\d+-r\d+$", stage)
                        or stage.endswith("-comeback")
                    )
                    if not continuation:
                        metrics[model]["starts"] += 1
                m = re.search(r"Finished (\S+) stage=(\S+) cli=(\S+)(?: model=(\S+))?", line)
                if m:
                    task_id, stage, _cli, model = m.groups()
                    model = model or active.get((task_id, stage))
                    if model:
                        metrics.setdefault(model, blank())
                        metrics[model]["completions"] += 1
                        log_completions += 1
                m = re.search(r"(?:Transient capacity hit on|Model capacity exhausted on|Model capacity exhausted for)\s+\S+/(\S+)", line)
                if m:
                    model = m.group(1).rstrip(".,);")
                    metrics.setdefault(model, blank())["capacity_hits"] += 1
                m = re.search(r"Upstream rate limit hit (?:on|for)\s+\S+/(\S+)", line)
                if m:
                    model = m.group(1).rstrip(".,);")
                    metrics.setdefault(model, blank())["rate_limit_hits"] += 1
                if "resuming session" in line.lower():
                    m_res = re.search(r"\b(?:agy|codex|claude)/([A-Za-z0-9._-]+)", line)
                    if m_res:
                        model = m_res.group(1).rstrip(".,);")
                        metrics.setdefault(model, blank())["resumes"] += 1
        except OSError:
            pass
    events = orch.store.list_recent_events(5000)
    for event in events:
        summary = str(event.get("summary") or "")
        if event.get("kind") == "model_failover":
            match = re.search(r"\S+/(\S+)\s*->", summary)
            if match:
                model = match.group(1)
                metrics.setdefault(model, blank())["failovers"] += 1
        if not log_completions:
            try:
                payload = json.loads(event.get("payload_json") or "{}")
                model = payload.get("_meta", {}).get("model") if isinstance(payload, dict) else None
                if model:
                    metrics.setdefault(str(model), blank())["completions"] += 1
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
    return metrics


def _tier_metrics(orch) -> dict[str, dict[str, int | float]]:
    """Aggregate terminal tier_outcome events by tier (S/M/L) for threshold calibration."""
    if hasattr(orch, "cfg"):
        _ensure_token_backfill(orch, orch.cfg)
    buckets: dict[str, dict[str, float | int]] = {
        t: {"tasks": 0, "duration_sum": 0.0, "rework_sum": 0, "escalated_count": 0, "token_sum": 0, "non_cached_sum": 0}
        for t in ("S", "M", "L")
    }
    events = orch.store.list_recent_events(5000)
    latest_by_task: dict[str, tuple[int, dict, dict]] = {}
    anonymous_outcomes: list[tuple[dict, dict]] = []
    for event in events:
        if event.get("kind") != "tier_outcome":
            continue
        try:
            payload = json.loads(event.get("payload_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        tid = str(event.get("task_id") or "").strip()
        if tid:
            ev_id = int(event.get("id") or 0)
            prev = latest_by_task.get(tid)
            if prev is None or ev_id > prev[0]:
                latest_by_task[tid] = (ev_id, event, payload)
        else:
            anonymous_outcomes.append((event, payload))

    outcome_events: list[tuple[dict, dict]] = [
        (ev, pl) for _, ev, pl in latest_by_task.values()
    ] + anonymous_outcomes
    outcome_task_ids: list[str] = list(latest_by_task.keys())

    tok_map = (
        orch.store.get_tasks_token_totals(outcome_task_ids)
        if (outcome_task_ids and hasattr(orch.store, "get_tasks_token_totals"))
        else {}
    )
    for event, payload in outcome_events:
        tier = str(payload.get("tier") or "M").strip().upper()
        if tier not in buckets:
            tier = "M"
        b = buckets[tier]
        b["tasks"] = int(b["tasks"]) + 1
        dur = payload.get("total_duration_sec")
        if not isinstance(dur, (int, float)):
            stage_durs = payload.get("stage_durations")
            if isinstance(stage_durs, dict):
                dur = sum(float(v) for v in stage_durs.values() if isinstance(v, (int, float)))
            else:
                dur = 0.0
        b["duration_sum"] = float(b["duration_sum"]) + float(dur)
        b["rework_sum"] = int(b["rework_sum"]) + int(payload.get("rework_count") or 0)
        if payload.get("escalated"):
            b["escalated_count"] = int(b["escalated_count"]) + 1
        tid = str(event.get("task_id") or "")
        tok_row = tok_map.get(tid)
        if tok_row and int(tok_row.get("total_tokens") or 0) > 0:
            b["token_sum"] = int(b["token_sum"]) + int(tok_row.get("total_tokens") or 0)
            b["non_cached_sum"] = int(b["non_cached_sum"]) + int(tok_row.get("non_cached_tokens") or 0)
        elif isinstance(payload.get("tokens"), dict):
            tmeta = payload["tokens"]
            b["token_sum"] = int(b["token_sum"]) + int(tmeta.get("total_tokens") or 0)
            b["non_cached_sum"] = int(b["non_cached_sum"]) + int(tmeta.get("non_cached_tokens") or 0)

    result: dict[str, dict[str, int | float]] = {}
    for tier in ("S", "M", "L"):
        b = buckets[tier]
        count = int(b["tasks"])
        esc_count = int(b["escalated_count"])
        result[tier] = {
            "tasks": count,
            "avg_duration_sec": round(float(b["duration_sum"]) / count, 2) if count else 0.0,
            "avg_rework": round(int(b["rework_sum"]) / count, 2) if count else 0.0,
            "escalated_count": esc_count,
            "escalation_rate": round(esc_count / count, 4) if count else 0.0,
            "avg_tokens": round(int(b["token_sum"]) / count) if count else 0,
            "avg_non_cached_tokens": round(int(b["non_cached_sum"]) / count) if count else 0,
        }
    return result


def _cleanup_terminal_worktrees(orch) -> list[str]:
    allowed = orch.cfg.worktrees_dir.resolve()
    cleaned: list[str] = []
    touched_projects: set[str] = set()
    for task in orch.store.list_tasks(1000):
        if task.status not in TERMINAL_STATES or not task.worktree_path:
            continue
        path = Path(task.worktree_path).resolve()
        in_bounds = path != allowed and allowed in path.parents
        if not path.exists():
            orch.store.clear_worktree_path(task.id)
            cleaned.append(task.id)
            if task.project_id and task.project_id in orch.cfg.projects:
                touched_projects.add(task.project_id)
            continue
        if not in_bounds:
            continue
        if task.project_id and task.project_id in orch.cfg.projects:
            project = orch.cfg.projects[task.project_id]
            touched_projects.add(task.project_id)
            try:
                with orch._mirror_lock(task.project_id):
                    remove_worktree(orch.cfg, project, path)
            except Exception:
                shutil.rmtree(path, ignore_errors=True)
        else:
            shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            orch.store.clear_worktree_path(task.id)
            cleaned.append(task.id)
    for pid in sorted(touched_projects):
        project = orch.cfg.projects.get(pid)
        if project is not None:
            try:
                with orch._mirror_lock(pid):
                    prune_worktrees(orch.cfg, project)
            except Exception:
                pass
    return cleaned


class WebServerHandle:
    def __init__(self, server, thread): self.server, self.thread = server, thread
    @property
    def url(self):
        host = self.server.server_address[0]
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        return f"http://{host}:{self.server.server_address[1]}"
    def stop(self): self.server.shutdown(); self.thread.join(timeout=2); self.server.server_close()


def make_handler(orch, scheduler, issue_syncer=None):
    issue_syncer = issue_syncer or IssueSyncRunner(orch)
    cfg = orch.cfg
    class Handler(BaseHTTPRequestHandler):
        server_version = "DevFlowWeb/1.0"
        def log_message(self, fmt, *args): return
        def _send(self, code, body, content_type="application/json; charset=utf-8", headers=None):
            raw = body if isinstance(body, bytes) else (json.dumps(body, ensure_ascii=False, default=_json_default).encode() if isinstance(body, (dict,list)) else str(body).encode())
            self.send_response(code); self.send_header("Content-Type", content_type); self.send_header("Content-Length", str(len(raw)))
            for k,v in (headers or {}).items(): self.send_header(k,v)
            self.end_headers(); self.wfile.write(raw)
        def _validate_body_limits(self):
            if (self.headers.get("Transfer-Encoding") or "").strip():
                self.close_connection = True
                self._send(413, {"error": "payload too large"}, headers={"Connection": "close"})
                return False, 0
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                return True, 0
            try:
                length = int(raw_len)
            except ValueError:
                self.close_connection = True
                self._send(400, {"error": "invalid Content-Length"}, headers={"Connection": "close"})
                return False, 0
            if length < 0:
                self.close_connection = True
                self._send(400, {"error": "invalid Content-Length"}, headers={"Connection": "close"})
                return False, 0
            if length > MAX_REQUEST_BODY_BYTES:
                self.close_connection = True
                self._send(413, {"error": "payload too large"}, headers={"Connection": "close"})
                return False, 0
            return True, length
        def _body(self):
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError:
                return {}
            if length <= 0 or length > MAX_REQUEST_BODY_BYTES:
                return {}
            try:
                value = json.loads(self.rfile.read(length) or b"{}")
                return value if isinstance(value, dict) else {}
            except Exception:
                return {}
        def _auth(self):
            cfg = orch.cfg
            local = self.client_address[0] in {"127.0.0.1", "::1"}
            required = cfg.web.require_auth_local or not local
            if not required: return True, required, local
            token = _token(cfg)
            bearer = self.headers.get("Authorization", "")
            if bearer.startswith("Bearer ") and hmac.compare_digest(bearer[7:], token): return True, required, local
            cookie = self.headers.get("Cookie", "")
            val = next((x.split("=",1)[1] for x in cookie.split("; ") if x.startswith("devflow_session=")), "")
            expected = hmac.new(token.encode(), b"devflow-session", hashlib.sha256).hexdigest()
            return bool(val and hmac.compare_digest(val, expected)), required, local
        def _check_host(self):
            if not _is_host_allowed(self.headers.get("Host"), orch.cfg):
                self._send(403, {"error": "forbidden host"})
                return False
            return True
        def _has_request_body(self):
            if (self.headers.get("Transfer-Encoding") or "").strip():
                return True
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                return False
            try:
                return int(raw_len) > 0
            except ValueError:
                return True
        def _check_write_request(self, *, require_json_body: bool):
            if not self._check_host():
                return False
            raw_origin = self.headers.get("Origin")
            if raw_origin is not None:
                norm_origin = _normalize_origin(raw_origin)
                if not norm_origin or norm_origin not in _allowed_origins_for_request(self.headers.get("Host"), orch.cfg):
                    self._send(403, {"error": "forbidden origin"})
                    return False
            ok_len, _ = self._validate_body_limits()
            if not ok_len:
                return False
            if require_json_body and self._has_request_body():
                ctype = (self.headers.get("Content-Type") or "").strip().lower()
                media_type = ctype.split(";", 1)[0].strip()
                if media_type != "application/json":
                    self._send(415, {"error": "Content-Type must be application/json"})
                    return False
            return True
        def _guard(self):
            ok, required, local = self._auth()
            if not ok: self._send(401, {"error":"authentication required"}); return False
            return True
        def _serve_static(self, name):
            static_root = (Path(__file__).parent / "static").resolve()
            if name in _STATIC_TEXT:
                path = static_root / name
                if not path.is_file():
                    return self._send(404, {"error": "not found"})
                return self._send(200, path.read_bytes(), _STATIC_TEXT[name], {"Cache-Control": "no-cache"})
            if _FONT_RE.fullmatch(name):
                fonts_root = (static_root / "fonts").resolve()
                path = (static_root / name).resolve()
                if fonts_root not in path.parents or not path.is_file():
                    return self._send(404, {"error": "not found"})
                return self._send(200, path.read_bytes(), "font/woff2", {"Cache-Control": "public, max-age=31536000, immutable"})
            return self._send(404, {"error": "not found"})
        def do_GET(self):
            cfg = orch.cfg
            u = urlparse(self.path); path = u.path
            if path.startswith("/api/") and not self._check_host():
                return
            if path == "/api/auth/status":
                ok, required, local = self._auth(); return self._send(200, {"authenticated":ok,"auth_required":required,"is_local":local,"lan_urls":_lan_urls(cfg.web.host,self.server.server_address[1])})
            if path == "/favicon.ico":
                return self._serve_static("favicon.svg")
            if path == "/" or path.startswith("/static/"):
                name = "index.html" if path == "/" else path.removeprefix("/static/")
                return self._serve_static(name)
            if not self._guard(): return
            qs = parse_qs(u.query)
            if path == "/api/board":
                try:
                    limit = int(qs.get("limit", [120])[0])
                except (TypeError, ValueError):
                    return self._send(400, {"error": "invalid limit"})
                if not 1 <= limit <= 200:
                    return self._send(400, {"error": "invalid limit"})
                project_id = qs.get("project_id", [None])[0] or None
                since = qs.get("since", [None])[0] or None
                return self._send(200, _board_payload(orch, cfg, limit=limit, project_id=project_id, since=since))
            if path == "/api/overview":
                counts = orch.store.count_tasks_by_status()
                usage = shutil.disk_usage(cfg.data_dir)
                cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                configured_conc = int(cfg.pipeline.issue_plan_concurrency)
                effective_conc = int(getattr(issue_syncer, "max_workers", configured_conc) or configured_conc)
                pipeline_policy = {
                    "require_plan_approval": bool(cfg.pipeline.require_plan_approval),
                    "max_rework": int(cfg.pipeline.max_rework),
                    "merge_method": str(cfg.pipeline.merge_method),
                    "abort_on_empty_diff": bool(cfg.pipeline.abort_on_empty_diff),
                    "abort_on_identical_diff": bool(cfg.pipeline.abort_on_identical_diff),
                    "codex_backend": str(cfg.pipeline.codex_backend),
                    "plan_review": bool(cfg.pipeline.plan_review),
                    "triage": bool(cfg.pipeline.triage),
                    "issue_plan_concurrency": effective_conc,
                    "issue_plan_concurrency_configured": configured_conc,
                    "issue_plan_concurrency_pending_restart": effective_conc != configured_conc,
                    "escalation": {
                        "max_files_S": int(cfg.pipeline.escalation.max_files_S),
                        "max_lines_S": int(cfg.pipeline.escalation.max_lines_S),
                        "max_files_M": int(cfg.pipeline.escalation.max_files_M),
                        "max_lines_M": int(cfg.pipeline.escalation.max_lines_M),
                        "escalated_effort_preset": cfg.pipeline.escalation.escalated_effort_preset,
                    },
                }
                return self._send(200,{"counts":counts,"active_tasks":sum(counts.get(x,0) for x in ("PLANNING","DEVELOPING","AUDITING","RELEASING")),"queued_tasks":counts.get("QUEUED",0),"project_count":len(orch.cfg.projects),"schedule_count":len(orch.store.list_schedules()),"lan_urls":_lan_urls(cfg.web.host,self.server.server_address[1]),"feishu_enabled":orch.notifier.enabled,"feishu_notify_mode":cfg.feishu.notify_mode,"model_health":_model_metrics(orch, cfg),"pool_cooldowns":cooldowns,"pipeline_policy":pipeline_policy,"proxy_configured":bool(cfg.proxy.http_proxy or cfg.proxy.https_proxy or cfg.proxy.all_proxy),"disk":{"total":usage.total,"used":usage.used,"free":usage.free},"worktree_count":orch.store.count_tasks_with_worktree()})
            if path == "/api/system/pool-cooldowns":
                cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                return self._send(200, {"pool_cooldowns": cooldowns})
            if path == "/api/tasks":
                try:
                    limit = int(qs.get("limit", [50])[0])
                except ValueError:
                    return self._send(400, {"error": "invalid limit"})
                if not 1 <= limit <= 200:
                    return self._send(400, {"error": "invalid limit"})
                try:
                    offset = int(qs.get("offset", [0])[0])
                except ValueError:
                    return self._send(400, {"error": "invalid offset"})
                if offset < 0:
                    return self._send(400, {"error": "invalid offset"})
                scope = qs.get("scope", ["all"])[0]
                if scope not in {"all", "active", "terminal"}:
                    return self._send(400, {"error": "invalid scope"})
                known = {"QUEUED", "PLANNING", "AWAITING_GO", "DEVELOPING", "AUDITING", "RELEASING", "AWAITING_RELEASE", "NEEDS_USER", "DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"}
                raw_status = qs.get("status", [None])[0]
                statuses = [x.strip().upper() for x in raw_status.split(",") if x.strip()] if raw_status else None
                if statuses and any(x not in known for x in statuses):
                    return self._send(400, {"error": "invalid status"})
                active = ["QUEUED", "PLANNING", "AWAITING_GO", "DEVELOPING", "AUDITING", "RELEASING", "AWAITING_RELEASE", "NEEDS_USER"]
                terminal = ["DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"]
                if scope == "active": statuses = [x for x in (statuses or active) if x in active] or ["__NO_MATCH__"]
                if scope == "terminal": statuses = [x for x in (statuses or terminal) if x in terminal] or ["__NO_MATCH__"]
                raw_days = qs.get("days", [None])[0]
                days_val = None
                if raw_days is not None and str(raw_days).strip() != "":
                    try:
                        days_val = int(raw_days)
                    except ValueError:
                        return self._send(400, {"error": "invalid days"})
                    if days_val <= 0:
                        return self._send(400, {"error": "invalid days"})
                date_from = qs.get("date_from", [None])[0] or None
                date_to = qs.get("date_to", [None])[0] or None
                ts_from = qs.get("ts_from", [None])[0] or None
                ts_to = qs.get("ts_to", [None])[0] or None
                sort_val = qs.get("sort", ["created_at"])[0] or "created_at"
                order_val = qs.get("order", ["desc"])[0] or "desc"
                _ensure_token_backfill(orch, cfg)
                try:
                    tasks, total = orch.store.query_tasks(
                        project_id=qs.get("project_id", [None])[0],
                        statuses=statuses,
                        q=qs.get("q", [None])[0],
                        days=days_val,
                        date_from=date_from,
                        date_to=date_to,
                        ts_from=ts_from,
                        ts_to=ts_to,
                        sort=sort_val,
                        order=order_val,
                        limit=limit,
                        offset=offset,
                    )
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                t_ids = [t.id for t in tasks]
                tok_map = orch.store.get_tasks_token_totals(t_ids) if hasattr(orch.store, "get_tasks_token_totals") else {}
                hints_map = orch.store.get_tasks_latest_runtime_hints(t_ids) if hasattr(orch.store, "get_tasks_latest_runtime_hints") else {}
                live_map = orch.registry.snapshot_activities() if hasattr(orch, "registry") and hasattr(orch.registry, "snapshot_activities") else {}
                resyncable_ids, _ = orch.store.resyncable_issue_snapshot(project_id=qs.get("project_id", [None])[0]) if hasattr(orch.store, "resyncable_issue_snapshot") else (set(), {})
                payload = [
                    _task_dict(
                        t,
                        cfg,
                        token_totals=tok_map.get(t.id),
                        runtime_hint=hints_map.get(t.id),
                        live_activity=live_map.get(t.id),
                        can_resync_issue=(t.id in resyncable_ids),
                    )
                    for t in tasks
                ]
                headers = {"X-Total-Count": str(total)}
                if qs.get("paged", ["0"])[0] == "1":
                    return self._send(200, {"items": payload, "total": total, "limit": limit, "offset": offset}, headers=headers)
                return self._send(200, payload, headers=headers)
            m = re.fullmatch(r"/api/tasks/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid task id"})
                _ensure_token_backfill(orch, cfg)
                t=orch.store.get_task(m.group(1))
                if not t:
                    return self._send(404,{"error":"not found"})
                task_dir = cfg.logs_dir / t.id
                try:
                    logs = [p.name for p in list_task_log_files(task_dir, logs_root=cfg.logs_dir, live_only=False)]
                    plan_file = resolve_safe_file(
                        task_dir, "plan.md", outer_root=cfg.logs_dir, allowed_names=("plan.md",)
                    )
                except PathBoundaryError as exc:
                    return self._send(403, {"error": str(exc)})
                except InvalidFileTargetError as exc:
                    return self._send(400, {"error": str(exc)})
                plan_md = plan_file.read_text(encoding="utf-8", errors="replace") if plan_file is not None else ""
                events = orch.store.list_events(t.id)
                latest_event_id = int(events[-1]["id"]) if events else 0
                token_usage = orch.store.get_task_token_usage(t.id) if hasattr(orch.store, "get_task_token_usage") else {"totals": dict(_EMPTY_TOKEN_SUMMARY), "by_stage": [], "steps": [], "has_estimated": False}
                hints = orch.store.get_tasks_latest_runtime_hints([t.id]) if hasattr(orch.store, "get_tasks_latest_runtime_hints") else {}
                live_act = orch.registry.get_activity(t.id) if hasattr(orch, "registry") and hasattr(orch.registry, "get_activity") else None
                can_resync = False
                if t.project_id and t.issue_number is not None and hasattr(orch.store, "resyncable_issue_snapshot"):
                    resyncable_ids, _ = orch.store.resyncable_issue_snapshot(project_id=t.project_id)
                    can_resync = t.id in resyncable_ids
                return self._send(200,{**_task_dict(t,cfg,token_totals=token_usage.get("totals"),runtime_hint=hints.get(t.id),live_activity=live_act,can_resync_issue=can_resync,include_detail=True),"events":events,"latest_event_id":latest_event_id,"log_files":logs,"plan_md":plan_md,"token_usage":token_usage})
            m = re.fullmatch(r"/api/tasks/([^/]+)/diff", path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid task id"})
                t = orch.store.get_task(m.group(1))
                if not t:
                    return self._send(404, {"error": "not found"})
                project = orch.cfg.projects.get(t.project_id) if t.project_id else None
                try:
                    result = inspect_task_diff(orch.cfg, project, t)
                    return self._send(200, result)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            m = re.fullmatch(r"/api/tasks/([^/]+)/logs", path)
            if m:
                task_id = m.group(1)
                if not _SAFE.fullmatch(task_id):
                    return self._send(400, {"error": "invalid task id"})
                raw_mode = qs.get("raw", ["0"])[0] == "1"
                try:
                    limit = int(qs.get("limit", ["200"])[0])
                except ValueError:
                    return self._send(400, {"error": "invalid limit"})
                if not 1 <= limit <= 1000:
                    return self._send(400, {"error": "invalid limit"})
                raw_before = qs.get("before", [None])[0]
                before_val = None
                if raw_before is not None and str(raw_before).strip() != "":
                    try:
                        before_val = int(raw_before)
                    except ValueError:
                        return self._send(400, {"error": "invalid before"})
                    if before_val < 0:
                        return self._send(400, {"error": "invalid before"})
                tdir = cfg.logs_dir / task_id
                requested = qs.get("file", [None])[0] or None
                try:
                    if requested:
                        file = resolve_safe_file(
                            tdir, requested, outer_root=cfg.logs_dir, allowed_suffixes=(".log",)
                        )
                    else:
                        live_files = list_task_log_files(tdir, logs_root=cfg.logs_dir, live_only=True)
                        all_files = live_files or list_task_log_files(tdir, logs_root=cfg.logs_dir, live_only=False)
                        file = all_files[-1] if all_files else None
                except PathBoundaryError as exc:
                    return self._send(403, {"error": str(exc)})
                except InvalidFileTargetError as exc:
                    return self._send(400, {"error": str(exc)})
                if file is None:
                    return self._send(404, {"error": "log not found"})
                page = read_log_page(file, before=before_val, limit=limit, raw_mode=raw_mode)
                task_obj = orch.store.get_task(task_id)
                is_terminal = bool(task_obj and task_obj.status in TERMINAL_STATES)
                return self._send(200, {
                    "task_id": task_id,
                    "file": file.name,
                    "lines": page["lines"],
                    "next_before": page["next_before"],
                    "has_more": page["has_more"],
                    "eof_offset": page["eof_offset"],
                    "is_terminal": is_terminal,
                })
            m = re.fullmatch(r"/api/tasks/([^/]+)/logs/stream", path)
            if m:
                task_id = m.group(1)
                if not _SAFE.fullmatch(task_id):
                    return self._send(400, {"error": "invalid task id"})
                tdir = cfg.logs_dir / task_id
                requested = qs.get("file", [None])[0] or None
                try:
                    if requested:
                        file = resolve_safe_file(
                            tdir, requested, outer_root=cfg.logs_dir, allowed_suffixes=(".log",)
                        )
                    else:
                        live_files = list_task_log_files(tdir, logs_root=cfg.logs_dir, live_only=True)
                        all_files = live_files or list_task_log_files(tdir, logs_root=cfg.logs_dir, live_only=False)
                        file = all_files[-1] if all_files else None
                except PathBoundaryError as exc:
                    return self._send(403, {"error": str(exc)})
                except InvalidFileTargetError as exc:
                    return self._send(400, {"error": str(exc)})
                if file is None:
                    return self._send(404, {"error": "log not found"})
                raw_mode = qs.get("raw", ["0"])[0] == "1"
                once_mode = qs.get("once", ["0"])[0] == "1"
                task_obj = orch.store.get_task(task_id)
                is_terminal = bool(task_obj and task_obj.status in TERMINAL_STATES)
                close_immediately = once_mode or is_terminal

                resume_file: str | None = None
                resume_offset: int | None = None
                last_event_id = (self.headers.get("Last-Event-ID") or "").strip()
                if last_event_id and ":" in last_event_id:
                    rf, ro = last_event_id.rsplit(":", 1)
                    try:
                        parsed_off = int(ro)
                        if parsed_off >= 0:
                            resume_file = rf
                            resume_offset = parsed_off
                    except ValueError:
                        pass
                elif qs.get("offset", [None])[0] is not None:
                    try:
                        parsed_off = int(qs.get("offset", [""])[0])
                        if parsed_off >= 0:
                            resume_file = file.name
                            resume_offset = parsed_off
                    except ValueError:
                        return self._send(400, {"error": "invalid offset"})

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close" if close_immediately else "keep-alive")
                self.end_headers()
                if close_immediately:
                    self.close_connection = True

                def _emit_line(fname: str, end_off: int, text: str) -> None:
                    self.wfile.write(f"id: {fname}:{end_off}\ndata: {text}\n\n".encode("utf-8"))
                    self.wfile.flush()

                def _emit_event(event_name: str, payload: dict) -> None:
                    body = json.dumps(payload, ensure_ascii=False)
                    self.wfile.write(f"event: {event_name}\ndata: {body}\n\n".encode("utf-8"))
                    self.wfile.flush()

                try:
                    current = file
                    file_size = current.stat().st_size
                    can_resume = (
                        resume_offset is not None
                        and resume_file == current.name
                        and 0 <= resume_offset <= file_size
                    )
                    if can_resume:
                        _emit_event("meta", {
                            "file": current.name,
                            "eof_offset": file_size,
                            "reset": False,
                            "resumed": True,
                        })
                        start_offset = int(resume_offset)
                    else:
                        page = read_log_page(current, before=None, limit=200, raw_mode=raw_mode)
                        _emit_event("meta", {
                            "file": current.name,
                            "next_before": page["next_before"],
                            "has_more": page["has_more"],
                            "eof_offset": page["eof_offset"],
                            "reset": True,
                            "resumed": False,
                        })
                        for text, end_off in zip(page["lines"], page["line_end_offsets"]):
                            _emit_line(current.name, end_off, text)
                        start_offset = int(page["eof_offset"])

                    fh = current.open("rb")
                    try:
                        fh.seek(start_offset)
                        # Drain any bytes written after start_offset (needed when resuming or file grew)
                        while True:
                            raw_line = fh.readline()
                            if not raw_line:
                                break
                            if not raw_line.endswith(b"\n") and not close_immediately:
                                fh.seek(fh.tell() - len(raw_line))
                                break
                            text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                            if is_useful_log_line(text, raw_mode=raw_mode):
                                _emit_line(current.name, fh.tell(), text)

                        if close_immediately:
                            _emit_event("eof", {
                                "file": current.name,
                                "reason": "once" if once_mode else "terminal",
                                "status": task_obj.status if task_obj else None,
                            })
                            return

                        ticks = 0
                        while ticks < 3600:
                            ticks += 1
                            if not requested:
                                try:
                                    latest = list_task_log_files(tdir, logs_root=cfg.logs_dir, live_only=True)
                                except (PathBoundaryError, InvalidFileTargetError):
                                    latest = []
                                if latest and latest[-1] != current:
                                    current = latest[-1]
                                    fh.close()
                                    fh = current.open("rb")
                                    self.wfile.write(f"data: --- 切换至新日志: {current.name} ---\n\n".encode("utf-8"))
                                    self.wfile.flush()
                            raw_line = fh.readline()
                            if raw_line:
                                if not raw_line.endswith(b"\n"):
                                    t_chk = orch.store.get_task(task_id)
                                    if not (t_chk and t_chk.status in TERMINAL_STATES):
                                        fh.seek(fh.tell() - len(raw_line))
                                        threading.Event().wait(0.2)
                                        continue
                                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                                if is_useful_log_line(text, raw_mode=raw_mode):
                                    _emit_line(current.name, fh.tell(), text)
                                continue
                            t_now = orch.store.get_task(task_id)
                            if t_now is not None and t_now.status in TERMINAL_STATES:
                                while True:
                                    rem = fh.readline()
                                    if not rem:
                                        break
                                    text = rem.decode("utf-8", errors="replace").rstrip("\r\n")
                                    if is_useful_log_line(text, raw_mode=raw_mode):
                                        _emit_line(current.name, fh.tell(), text)
                                _emit_event("eof", {
                                    "file": current.name,
                                    "reason": "terminal",
                                    "status": t_now.status,
                                })
                                self.close_connection = True
                                return
                            if ticks % 20 == 0:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            threading.Event().wait(0.5)
                    finally:
                        fh.close()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            if path == "/api/projects":
                result = []
                synced_counts = orch.store.count_synced_issues_by_project() if hasattr(orch.store, "count_synced_issues_by_project") else {}
                _, resyncable_counts = orch.store.resyncable_issue_snapshot() if hasattr(orch.store, "resyncable_issue_snapshot") else (set(), {})
                sync_statuses = issue_syncer.snapshot_status() if issue_syncer else {}
                for p in orch.cfg.projects.values():
                    mirror = cfg.repos_dir / p.id
                    last_commit = None
                    if (mirror / ".git").exists():
                        try:
                            last_commit = subprocess.run(["git", "-C", str(mirror), "log", "-1", "--format=%cI"], capture_output=True, text=True, timeout=5).stdout.strip() or None
                        except (OSError, subprocess.SubprocessError):
                            pass
                    wf_status = workflow_execution_status(p.default_workflow, orch.cfg.workflows)
                    result.append({"id":p.id,"label":p.label,"repository":p.repository,"default_branch":p.default_branch,"default_workflow":p.default_workflow,"workflow_execution_status":wf_status,"workflow_execution_label":workflow_execution_label(wf_status),"aliases":list(p.aliases),"stack":p.stack,"description":p.description,"test_commands":[list(x) for x in p.test_commands],"setup_commands":[list(x) for x in p.setup_commands],"shared_links":[dict(x) for x in p.shared_links],"sensitive_paths":list(p.sensitive_paths),"max_dev_concurrency":int(getattr(p,"max_dev_concurrency",0) or 0),"github_issues":p.github_issues.to_dict(),"synced_issue_count":int(synced_counts.get(p.id, 0)),"resyncable_issue_count":int(resyncable_counts.get(p.id, 0)),"last_issue_sync":sync_statuses.get(p.id),"deploy":p.deploy,"release":p.release,"has_explicit_release":p.has_explicit_release,"mirror_status":"ready" if (mirror/".git").exists() else "missing","last_commit_at":last_commit,"worktree_count":sum(1 for t in orch.store.list_tasks(1000) if t.project_id==p.id and t.worktree_path)})
                return self._send(200, result)
            if path == "/api/memory":
                try:
                    return self._send(200, orch.memory.list_entries(orch.cfg.projects.keys(), orch.cfg.roles.keys()))
                except PathBoundaryError as exc:
                    return self._send(403, {"error": str(exc)})
                except InvalidFileTargetError as exc:
                    return self._send(400, {"error": str(exc)})
            if path == "/api/schedules": return self._send(200, orch.store.list_schedules())
            if path == "/api/schedules/meta":
                tz_info = detect_host_timezone()
                return self._send(200, {
                    **tz_info,
                    "require_plan_approval": bool(orch.cfg.pipeline.require_plan_approval),
                })
            if path == "/api/schedules/runs": return self._send(200, orch.store.list_schedule_runs(qs.get("schedule_id",[None])[0]))
            if path == "/api/roles":
                return self._send(
                    200,
                    {
                        r: {
                            "role": r,
                            "cli": v.cli,
                            "model": v.model,
                            "effort": v.effort,
                            "timeout_sec": v.timeout_sec,
                            "idle_timeout_sec": v.idle_timeout_sec,
                            "heartbeat_sec": v.heartbeat_sec,
                            "service_tier": v.service_tier,
                            "name": v.display_name,
                            "description": v.description,
                            "mode": v.mode,
                            "system_prompt": v.system_prompt,
                            "fallback": [_fallback_dict(x) for x in v.fallback],
                        }
                        for r, v in orch.cfg.roles.items()
                    },
                )
            if path == "/api/bots": return self._send(200, [_bot_dict(r, v, r in orch.cfg.feishu.bots) for r, v in orch.cfg.roles.items()])
            if path == "/api/workflows": return self._send(200, [_workflow_dict(w) for w in orch.cfg.workflows.values()])
            if path == "/api/metrics/models": return self._send(200,_model_metrics(orch, cfg))
            if path == "/api/metrics/tokens":
                _ensure_token_backfill(orch, cfg)
                raw_days = str(qs.get("days", ["all"])[0] or "all").strip().lower()
                if raw_days == "all":
                    days_val = None
                elif raw_days in {"1", "7", "30"}:
                    days_val = int(raw_days)
                else:
                    return self._send(400, {"error": "invalid days"})
                return self._send(200, orch.store.query_token_analytics(days=days_val, configured_models=_configured_model_list(orch.cfg)))
            if path == "/api/metrics/tiers": return self._send(200,_tier_metrics(orch))
            return self._send(404,{"error":"not found"})
        def do_POST(self):
            cfg = orch.cfg
            if not self._check_write_request(require_json_body=True): return
            path=urlparse(self.path).path
            if path == "/api/auth/login":
                token=_token(cfg); supplied=str(self._body().get("token", ""))
                if not hmac.compare_digest(supplied,token): return self._send(401,{"error":"invalid token"})
                value=hmac.new(token.encode(), b"devflow-session", hashlib.sha256).hexdigest(); return self._send(200,{"authenticated":True},headers={"Set-Cookie":f"devflow_session={value}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000"})
            if path == "/api/auth/logout": return self._send(200,{"authenticated":False},headers={"Set-Cookie":"devflow_session=; Max-Age=0; Path=/"})
            if not self._guard(): return
            body=self._body()
            if path == "/api/tasks":
                request_text = str(body.get("request_text", "")).strip()
                if not request_text:
                    return self._send(400, {"error": "request_text is required"})
                raw_pid = body.get("project_id")
                project_id = str(raw_pid).strip() if raw_pid is not None and str(raw_pid).strip() else None
                if project_id and project_id not in orch.cfg.projects:
                    return self._send(400, {"error": "unknown project_id"})
                project_locked = bool(project_id)
                preset = str(body.get("preset", "")).strip()
                release_text = str(body.get("release_text", "") or "").strip()
                request_text = compose_task_request_text(
                    orch.cfg,
                    request_text,
                    project_id=None,
                    preset=preset,
                    release_text=release_text,
                )
                root=f"web-{uuid.uuid4().hex[:12]}"
                message_id = root
                if orch.notifier.enabled:
                    feishu_text = f"[项目: {project_id}] {request_text}" if project_locked else request_text
                    try:
                        message_id = orch.notifier.send_chat(
                            cfg.feishu.chat_id, feishu_text, f"web-task-{root}"
                        )
                    except Exception as exc:
                        return self._send(502, {"error": f"Feishu message failed: {exc}"})
                msg=IncomingMessage(
                    message_id,
                    cfg.feishu.chat_id,
                    None,
                    None,
                    message_id,
                    cfg.feishu.owner_open_id,
                    request_text,
                    True,
                    project_id=project_id,
                    project_locked=project_locked,
                )
                threading.Thread(target=orch.handle_incoming,args=(msg,),daemon=True).start(); return self._send(202,{"root_message_id":message_id})
            m = re.fullmatch(r"/api/tasks/([^/]+)/action", path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid task id"})
                action = str(body.get("action", "")).strip()
                text = str(body.get("text", action))
                if action == "set_tier":
                    target_tier = str(body.get("tier") or body.get("text") or "").strip().upper()
                    try:
                        updated, changed, notice = orch.change_task_tier(m.group(1), target_tier)
                    except KeyError as exc:
                        return self._send(404, {"error": str(exc)})
                    except TaskStateConflictError as exc:
                        return self._send(409, {"error": str(exc)})
                    except ValueError as exc:
                        return self._send(400, {"error": str(exc)})
                    return self._send(200, {
                        "ok": True,
                        "changed": changed,
                        "tier": updated.tier,
                        "effective_tier": updated.effective_tier,
                        "notice": notice,
                    })
                if action == "reopen":
                    res = orch.prepare_control_action(
                        m.group(1),
                        "reopen",
                        text=str(body.get("text", "") or ""),
                        trigger_id=f"web-{uuid.uuid4().hex[:12]}",
                    )
                    if not res.ok:
                        return self._send(res.http_status, {"error": res.message, "status": res.current_status})
                    if res.background is not None:
                        threading.Thread(target=res.background, daemon=True).start()
                        return self._send(202, {"ok": True, "status": res.current_status, "message": res.message})
                    return self._send(200, {"ok": True, "status": res.current_status, "message": res.message})
                if action == "reply":
                    t = orch.store.get_task(m.group(1))
                    if not t:
                        return self._send(404, {"error": "not found"})
                    if t.status not in {"AWAITING_GO", "NEEDS_USER"}:
                        return self._send(
                            409,
                            {"error": f"当前任务状态为 {t.status}，不支持回复（仅待确认方案或待人工介入状态可回复）。", "status": t.status},
                        )
                    reply_text = str(body.get("text", "") or "").strip()
                    if not reply_text:
                        return self._send(400, {"error": "回复内容不能为空"})
                    explicit_resume_stage: str | None = None
                    raw_rs = body.get("resume_stage")
                    if raw_rs is not None and str(raw_rs).strip() != "":
                        rs = str(raw_rs).strip().upper()
                        allowed = allowed_resume_stages_for_task(t, orch.cfg.projects)
                        if rs not in allowed:
                            return self._send(
                                400,
                                {"error": f"不允许从阶段 {rs} 恢复（当前允许：{', '.join(allowed) or '无'}）"},
                            )
                        explicit_resume_stage = rs
                    msg = IncomingMessage(
                        f"web-{uuid.uuid4().hex[:12]}",
                        t.chat_id,
                        t.root_message_id,
                        t.root_message_id,
                        t.thread_id or t.root_message_id,
                        cfg.feishu.owner_open_id,
                        reply_text,
                        False,
                        resume_stage=explicit_resume_stage,
                        allow_terminal_reopen=False,
                    )
                    threading.Thread(target=orch.handle_incoming, args=(msg,), daemon=True).start()
                    return self._send(202, {"ok": True, "status": t.status})
                raw_rs = body.get("resume_stage") if action == "retry" else None
                explicit_rs = str(raw_rs).strip().upper() if raw_rs is not None and str(raw_rs).strip() != "" else None
                res = orch.prepare_control_action(
                    m.group(1),
                    action,
                    text=text,
                    trigger_id=f"web-{uuid.uuid4().hex[:12]}",
                    resume_stage=explicit_rs,
                )
                if not res.ok:
                    return self._send(res.http_status, {"error": res.message, "status": res.current_status})
                if res.background is not None:
                    threading.Thread(target=res.background, daemon=True).start()
                    return self._send(202, {"ok": True, "status": res.current_status, "message": res.message})
                return self._send(200, {"ok": True, "status": res.current_status, "message": res.message})
            if path == "/api/projects/probe":
                try:return self._send(200,probe_github_repo(cfg,str(body.get("repository", ""))))
                except Exception as e:return self._send(400,{"error":str(e)})
            m = re.fullmatch(r"/api/projects/([^/]+)/release/draft", path)
            if m:
                pid = m.group(1)
                if not _SAFE.fullmatch(pid):
                    return self._send(400, {"error": "invalid project id"})
                if pid not in orch.cfg.projects:
                    return self._send(404, {"error": "project not found"})
                text = str(body.get("text", "") or "").strip()
                if not text:
                    return self._send(400, {"error": "text is required"})
                prev_draft = body.get("previous_draft")
                if prev_draft is not None and not isinstance(prev_draft, dict):
                    return self._send(400, {"error": "previous_draft must be an object"})
                try:
                    result = orch.draft_project_release(pid, text, previous_draft=prev_draft)
                    return self._send(200, result)
                except KeyError as exc:
                    return self._send(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                except Exception as exc:
                    return self._send(500, {"error": f"起草发布方案失败：{exc}"})
            m = re.fullmatch(r"/api/projects/([^/]+)/test-check", path)
            if m:
                pid = m.group(1)
                if pid not in orch.cfg.projects:
                    return self._send(404, {"error": "project not found"})
                try:
                    report = verify_project_baseline(orch.cfg, orch.cfg.projects[pid])
                    return self._send(200, {"id": pid, "passed": report.passed, "summary": report.summary, "output": report.output[-12000:]})
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
            m = re.fullmatch(r"/api/tasks/([^/]+)/resync-issue", path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid task id"})
                t = orch.store.get_task(m.group(1))
                if not t:
                    return self._send(404, {"error": "not found"})
                if not t.project_id or t.issue_number is None:
                    return self._send(400, {"error": "该任务未关联 GitHub Issue"})
                try:
                    return self._send(200, issue_syncer.resync_issue(t.project_id, int(t.issue_number), async_plan=True))
                except IssueResyncConflictError as exc:
                    return self._send(409, {"error": str(exc)})
                except KeyError:
                    return self._send(404, {"error": "project not found"})
                except (IssueResyncRejectedError, ValueError) as exc:
                    return self._send(400, {"error": str(exc)})
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
            m = re.fullmatch(r"/api/projects/([^/]+)/issues/([^/]+)/resync", path)
            if m:
                pid, raw_num = m.group(1), m.group(2)
                if pid not in orch.cfg.projects:
                    return self._send(404, {"error": "project not found"})
                try:
                    issue_num = int(raw_num)
                except ValueError:
                    return self._send(400, {"error": "invalid issue number"})
                if issue_num <= 0:
                    return self._send(400, {"error": "invalid issue number"})
                try:
                    return self._send(200, issue_syncer.resync_issue(pid, issue_num, async_plan=True))
                except IssueResyncConflictError as exc:
                    return self._send(409, {"error": str(exc)})
                except (IssueResyncRejectedError, ValueError) as exc:
                    return self._send(400, {"error": str(exc)})
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
            m = re.fullmatch(r"/api/projects/([^/]+)/sync-issues", path)
            if m:
                pid = m.group(1)
                if pid not in orch.cfg.projects:
                    return self._send(404, {"error": "project not found"})
                resync_terminated = bool(body.get("resync_terminated", False))
                try:
                    return self._send(200, issue_syncer.sync_project(pid, async_plan=True, resync_terminated=resync_terminated))
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
            if path == "/api/issues/sync":
                resync_terminated = bool(body.get("resync_terminated", False))
                try:
                    return self._send(200, issue_syncer.sync_all(async_plan=True, resync_terminated=resync_terminated))
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
            m = re.fullmatch(r"/api/projects/([^/]+)/sync", path)
            if m:
                if m.group(1) not in orch.cfg.projects:
                    return self._send(404, {"error": "project not found"})
                try:
                    from .git_ops import ensure_clean_mirror
                    mirror = ensure_clean_mirror(orch.cfg, orch.cfg.projects[m.group(1)])
                    return self._send(200, {"id": m.group(1), "mirror": str(mirror), "status": "ready"})
                except Exception as e: return self._send(400, {"error": str(e)})
            if path == "/api/projects":
                try:new=save_project(cfg.config_path or Path("config.yaml"),str(body.pop("id")),body); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,new)
                except Exception as e:return self._send(400,{"error":str(e)})
            if path == "/api/bots":
                try:
                    bid = str(body.pop("id", body.pop("bot_id", ""))); new = save_bot_config(cfg.config_path or Path("config.yaml"), bid, body); reload_config_into(orch, cfg.config_path or Path("config.yaml")); return self._send(200, new)
                except Exception as e:return self._send(400,{"error":str(e)})
            if path == "/api/workflows":
                try:
                    wid = str(body.pop("id", body.pop("workflow_id", ""))); new = save_workflow(cfg.config_path or Path("config.yaml"), wid, body, orch.cfg.roles); reload_config_into(orch, cfg.config_path or Path("config.yaml")); return self._send(200, new)
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/schedules/([^/]+)/run",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid schedule id"})
                try:
                    return self._send(202,scheduler.run_now(m.group(1)))
                except KeyError:
                    return self._send(404, {"error": "schedule not found"})
            if path == "/api/schedules":
                try:
                    validate_cron(body["cron_expr"])
                    project_id, preset = _validate_schedule_fields(orch.cfg, body, existing=None)
                    sid = str(body.get("id") or uuid.uuid4().hex[:12])
                    return self._send(
                        200,
                        orch.store.upsert_schedule(
                            schedule_id=sid,
                            name=str(body.get("name", sid)),
                            project_id=project_id,
                            cron_expr=body["cron_expr"],
                            mode=body.get("mode", "inspect"),
                            prompt=str(body.get("prompt", "")),
                            preset=preset,
                            enabled=bool(body.get("enabled", True)),
                        ),
                    )
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/system/cleanup-worktrees":
                return self._send(200, {"cleaned_task_ids": _cleanup_terminal_worktrees(orch)})
            if path == "/api/system/pool-cooldowns/clear":
                if body.get("all") is True:
                    cleared = orch.clear_all_pool_cooldowns() if hasattr(orch, "clear_all_pool_cooldowns") else 0
                    cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                    return self._send(200, {"ok": True, "cleared": cleared, "pool_cooldowns": cooldowns})
                pool_key = str(body.get("pool_key") or "").strip()
                if not pool_key:
                    return self._send(400, {"error": "pool_key or all=true required"})
                if not _POOL_KEY_RE.fullmatch(pool_key):
                    return self._send(400, {"error": "invalid pool key"})
                cleared = orch.clear_pool_cooldown(pool_key) if hasattr(orch, "clear_pool_cooldown") else False
                cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                return self._send(200, {"ok": True, "cleared": bool(cleared), "pool_key": pool_key, "pool_cooldowns": cooldowns})
            return self._send(404,{"error":"not found"})
        def do_PUT(self):
            cfg = orch.cfg
            if not self._check_write_request(require_json_body=True): return
            if not self._guard(): return
            path=urlparse(self.path).path; body=self._body()
            if path == "/api/memory":
                try:
                    orch.memory.write(body.get("scope"), body.get("key"), body.get("content", ""))
                    return self._send(200, {"ok": True})
                except PathBoundaryError as exc:
                    return self._send(403, {"error": str(exc)})
                except (InvalidFileTargetError, ValueError) as exc:
                    return self._send(400, {"error": str(exc)})
            m=re.fullmatch(r"/api/projects/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid project id"})
                try:new=save_project(cfg.config_path or Path("config.yaml"),m.group(1),body); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,new)
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/roles/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid role"})
                try:new=save_role_config(cfg.config_path or Path("config.yaml"),m.group(1),body); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,new)
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/bots/([^/]+)",path)
            if m:
                try:new=save_bot_config(cfg.config_path or Path("config.yaml"),m.group(1),body); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,new)
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/workflows/([^/]+)",path)
            if m:
                try:new=save_workflow(cfg.config_path or Path("config.yaml"),m.group(1),body,orch.cfg.roles); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,new)
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/schedules/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid schedule id"})
                try:
                    validate_cron(body["cron_expr"])
                    existing = orch.store.get_schedule(m.group(1))
                    project_id, preset = _validate_schedule_fields(orch.cfg, body, existing=existing)
                    body["id"] = m.group(1)
                    return self._send(
                        200,
                        orch.store.upsert_schedule(
                            schedule_id=m.group(1),
                            name=body.get("name", (existing or {}).get("name", m.group(1))),
                            project_id=project_id,
                            cron_expr=body["cron_expr"],
                            mode=body.get("mode", (existing or {}).get("mode", "inspect")),
                            prompt=body.get("prompt", (existing or {}).get("prompt", "")),
                            preset=preset,
                            enabled=bool(body.get("enabled", (existing or {}).get("enabled", True))),
                        ),
                    )
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            return self._send(404,{"error":"not found"})
        def do_DELETE(self):
            cfg = orch.cfg
            if not self._check_write_request(require_json_body=False): return
            if not self._guard(): return
            path=urlparse(self.path).path
            if path == "/api/system/pool-cooldowns":
                cleared = orch.clear_all_pool_cooldowns() if hasattr(orch, "clear_all_pool_cooldowns") else 0
                cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                return self._send(200, {"ok": True, "cleared": cleared, "pool_cooldowns": cooldowns})
            m = re.fullmatch(r"/api/system/pool-cooldowns/([^/]+)", path)
            if m:
                pool_key = unquote(m.group(1))
                if not _POOL_KEY_RE.fullmatch(pool_key):
                    return self._send(400, {"error": "invalid pool key"})
                deleted = orch.clear_pool_cooldown(pool_key) if hasattr(orch, "clear_pool_cooldown") else False
                cooldowns = orch.list_pool_cooldowns() if hasattr(orch, "list_pool_cooldowns") else []
                return self._send(200, {"ok": True, "deleted": bool(deleted), "pool_key": pool_key, "pool_cooldowns": cooldowns})
            m=re.fullmatch(r"/api/projects/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid project id"})
                ok=delete_project(cfg.config_path or Path("config.yaml"),m.group(1)); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,{"deleted":ok})
            m=re.fullmatch(r"/api/bots/([^/]+)",path)
            if m:
                try: ok=delete_bot_config(cfg.config_path or Path("config.yaml"),m.group(1)); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,{"deleted":ok})
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/workflows/([^/]+)",path)
            if m:
                try: ok=delete_workflow(cfg.config_path or Path("config.yaml"),m.group(1)); reload_config_into(orch,cfg.config_path or Path("config.yaml")); return self._send(200,{"deleted":ok})
                except Exception as e:return self._send(400,{"error":str(e)})
            m=re.fullmatch(r"/api/schedules/([^/]+)",path)
            if m:
                if not _SAFE.fullmatch(m.group(1)):
                    return self._send(400, {"error": "invalid schedule id"})
                return self._send(200,{"deleted":orch.store.delete_schedule(m.group(1))})
            return self._send(404,{"error":"not found"})
    return Handler


def start_web_server(orch, scheduler=None, host=None, port=None, issue_syncer=None):
    scheduler = scheduler or ScheduleRunner(orch)
    issue_syncer = issue_syncer or IssueSyncRunner(orch)
    host = orch.cfg.web.host if host is None else host
    port = orch.cfg.web.port if port is None else port
    server=ThreadingHTTPServer((host,port),make_handler(orch,scheduler,issue_syncer=issue_syncer)); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start(); return WebServerHandle(server,thread)
