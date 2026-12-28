"""Unified, killable subprocess runners for agy, codex, and claude CLIs."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import platform
from pathlib import Path
import re
import signal
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

from .config import AppConfig, RoleConfig
from .readonly_guard import ReadOnlyGuard, ReadOnlyViolation
from .store import canonical_stage

log = logging.getLogger("devflow.runners")


class CancelledError(RuntimeError):
    """Raised when a running CLI subprocess is cancelled by the user."""


class ModelCapacityError(RuntimeError):
    """Raised when upstream reports single-model capacity exhaustion / deadlock."""

    def __init__(self, message: str, *, session_id: str | None = None, had_progress: bool = False) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.had_progress = had_progress


class ModelRateLimitError(RuntimeError):
    """Raised when upstream reports account/IP rate-limit or quota exhaustion (429 / retry limit)."""

    def __init__(self, message: str, *, session_id: str | None = None, had_progress: bool = False) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.had_progress = had_progress


def quota_pool_key(cli: str, model: str) -> str:
    """Return the upstream quota pool key for rate-limit blacklisting."""
    cli_norm = str(cli or "").strip().lower()
    model_str = str(model or "").strip()
    model_lower = model_str.lower()
    if cli_norm == "agy":
        if model_lower.startswith("gemini"):
            return "agy:gemini"
        if model_lower.startswith(("claude", "gpt")):
            return "agy:claude_gpt"
        return f"agy:{model_str}"
    return cli_norm


POOL_COOLDOWNS_META_KEY = "pool_cooldowns"
_POOL_COOLDOWN_PREFIX_RE = re.compile(
    r"^\[pool_cooldown\s+pool=([^\s\]]+)\s+until=([^\s\]]+)\]\s*(.*)$",
    re.DOTALL,
)
_LOG_SUFFIX_RE = re.compile(
    r"[。，,\s]*(?:已保留)?[（(]?(?:实时)?日志\s*[:：]\s*`[^`]*`[）)]?[。.]?",
)
_LIVE_LOG_PATH_RE = re.compile(r"(?:/[^\s`'\"()]+)+\.live\.log")

_DURATION_PART_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z])",
    re.IGNORECASE,
)
_DURATION_SEQ = (
    r"(\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z])"
    r"(?:\s*(?:,|and)?\s*\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z]))*)"
)
_REL_EXPLICIT_RE = re.compile(
    r"(?:resets?\s+in|try\s+again\s+in|retry\s+(?:again\s+)?(?:in|after)|available\s+(?:again\s+)?in|wait\s+(?:for\s+)?)\s*"
    + _DURATION_SEQ,
    re.IGNORECASE,
)
_REL_BARE_IN_RE = re.compile(r"\bin\s+" + _DURATION_SEQ, re.IGNORECASE)
_ABS_TIME_RE = re.compile(
    r"(?:try\s+again|resets?|available(?:\s+again)?|retry(?:\s+again)?)\s+at\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)?(?![a-zA-Z])",
    re.IGNORECASE,
)


def _strip_log_paths(text: str) -> str:
    cleaned = _LOG_SUFFIX_RE.sub("", str(text or ""))
    cleaned = _LIVE_LOG_PATH_RE.sub("", cleaned)
    return cleaned.strip()


def sanitize_rate_limit_reason(error_text: str, *, max_len: int = 240) -> str:
    """Strip local log paths and collapse whitespace for safe display/API output."""
    cleaned = _strip_log_paths(error_text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" 。.;；")
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _parse_duration_seconds(seq_text: str) -> int:
    total = 0.0
    for val_s, unit in _DURATION_PART_RE.findall(seq_text):
        val = float(val_s)
        u = unit.lower()
        if u in ("d", "day", "days"):
            total += val * 86400.0
        elif u in ("h", "hr", "hrs", "hour", "hours"):
            total += val * 3600.0
        elif u in ("m", "min", "mins", "minute", "minutes"):
            total += val * 60.0
        elif u in ("s", "sec", "secs", "second", "seconds"):
            total += val
    return int(round(total))


def _ensure_local_tz(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return now


def parse_rate_limit_reset_time(
    error_text: str,
    *,
    now: datetime | None = None,
    default_sec: int = 900,
    buffer_sec: int = 60,
    max_sec: int = 86400,
) -> tuple[datetime, bool]:
    """Parse reset time from a rate-limit error message.

    Returns `(cooldown_until_utc, parsed_from_message)`.
    Supports relative durations (e.g. `Resets in 4h0m23s`, `try again in 15 minutes`,
    `in 2h 30m`) and local-timezone absolute clock times (e.g. `try again at 3:49 PM`).
    """
    now_local = _ensure_local_tz(now)
    buf = max(0, int(buffer_sec))
    cap = max(1, int(max_sec))
    fallback = min(cap, max(1, int(default_sec)))
    clean_text = _strip_log_paths(error_text)

    # 1. Relative duration (explicit trigger preferred, then bare `in <duration>`)
    for rx in (_REL_EXPLICIT_RE, _REL_BARE_IN_RE):
        m = rx.search(clean_text)
        if m:
            dur_sec = _parse_duration_seconds(m.group(1))
            if dur_sec > 0:
                eff_sec = min(cap, dur_sec + buf)
                return (now_local + timedelta(seconds=eff_sec)).astimezone(timezone.utc), True

    # 2. Absolute local time of day (e.g. `try again at 3:49 PM`, `try again at 15:49`)
    m_abs = _ABS_TIME_RE.search(clean_text)
    if m_abs:
        hour = int(m_abs.group(1))
        minute = int(m_abs.group(2))
        second = int(m_abs.group(3) or 0)
        ampm = (m_abs.group(4) or "").lower()
        valid = False
        if ampm in ("am", "pm"):
            if 1 <= hour <= 12 and 0 <= minute <= 59 and 0 <= second <= 59:
                if ampm == "am":
                    hour = 0 if hour == 12 else hour
                else:
                    hour = 12 if hour == 12 else hour + 12
                valid = True
        else:
            if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
                valid = True
        if valid:
            target = now_local.replace(hour=hour, minute=minute, second=second, microsecond=0)
            if target <= now_local:
                target = target + timedelta(days=1)
            target_with_buf = target + timedelta(seconds=buf)
            delta_sec = (target_with_buf - now_local).total_seconds()
            if delta_sec > cap:
                target_with_buf = now_local + timedelta(seconds=cap)
            return target_with_buf.astimezone(timezone.utc), True

    # 3. Fallback default cooldown
    return (now_local + timedelta(seconds=fallback)).astimezone(timezone.utc), False


def format_pool_cooldown_reason(entry: dict[str, Any]) -> str:
    pool_key = str(entry.get("pool_key") or "")
    until = str(entry.get("cooldown_until") or "")
    reason = str(entry.get("reason") or "")
    return f"[pool_cooldown pool={pool_key} until={until}] {reason}".strip()


def parse_pool_cooldown_reason(reason: str) -> dict[str, str] | None:
    m = _POOL_COOLDOWN_PREFIX_RE.match(str(reason or "").strip())
    if not m:
        return None
    return {
        "pool_key": m.group(1),
        "cooldown_until": m.group(2),
        "reason": m.group(3).strip(),
    }


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _fmt_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PoolCooldownTracker:
    """Thread-safe, SQLite-backed cross-task quota pool circuit breaker."""

    def __init__(
        self,
        store: Any = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._clock = clock
        self._entries: dict[str, dict[str, Any]] = {}
        self._probing_pools: set[str] = set()
        if store is not None:
            self._load_from_store()

    def _now_local(self) -> datetime:
        return _ensure_local_tz(self._clock() if self._clock is not None else None)

    def _now_utc(self) -> datetime:
        return self._now_local().astimezone(timezone.utc)

    def attach_store(self, store: Any) -> None:
        with self._lock:
            self._store = store
            if store is not None:
                self._load_from_store()

    def _load_from_store(self) -> None:
        if self._store is None or not hasattr(self._store, "get_meta"):
            return
        raw = self._store.get_meta(POOL_COOLDOWNS_META_KEY)
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            log.warning("Ignoring corrupt kv_meta[%s] payload", POOL_COOLDOWNS_META_KEY)
            return
        if not isinstance(data, dict):
            return
        now_utc = self._now_utc()
        loaded: dict[str, dict[str, Any]] = {}
        pruned = False
        for pool_key, item in data.items():
            if not isinstance(pool_key, str) or not isinstance(item, dict):
                pruned = True
                continue
            until_dt = _parse_iso_utc(item.get("cooldown_until"))
            if until_dt is None or until_dt <= now_utc:
                pruned = True
                continue
            loaded[pool_key] = {
                "cooldown_until": _fmt_iso_utc(until_dt),
                "reason": sanitize_rate_limit_reason(str(item.get("reason") or "")),
                "hit_at": str(item.get("hit_at") or _fmt_iso_utc(now_utc)),
                "source_model": str(item.get("source_model") or ""),
            }
        # Merge without clobbering newer in-memory entries
        for pool_key, item in loaded.items():
            if pool_key not in self._entries:
                self._entries[pool_key] = item
        if pruned:
            self._persist_locked()

    def _persist_locked(self) -> None:
        if self._store is None:
            return
        if not self._entries:
            if hasattr(self._store, "delete_meta"):
                self._store.delete_meta(POOL_COOLDOWNS_META_KEY)
            elif hasattr(self._store, "set_meta"):
                self._store.set_meta(POOL_COOLDOWNS_META_KEY, "{}")
            return
        if hasattr(self._store, "set_meta"):
            self._store.set_meta(
                POOL_COOLDOWNS_META_KEY,
                json.dumps(self._entries, ensure_ascii=False),
            )

    def record_rate_limit(
        self,
        cli: str,
        model: str,
        error_text: str,
        pipeline_cfg: Any = None,
    ) -> tuple[dict[str, Any], bool]:
        pool_key = quota_pool_key(cli, model)
        default_sec = int(getattr(pipeline_cfg, "pool_cooldown_default_sec", 900) or 900)
        buffer_sec = int(getattr(pipeline_cfg, "pool_cooldown_buffer_sec", 60))
        max_sec = int(getattr(pipeline_cfg, "pool_cooldown_max_sec", 86400) or 86400)
        now_local = self._now_local()
        now_utc = now_local.astimezone(timezone.utc)
        until_utc, _parsed = parse_rate_limit_reset_time(
            error_text,
            now=now_local,
            default_sec=default_sec,
            buffer_sec=buffer_sec,
            max_sec=max_sec,
        )
        clean_reason = sanitize_rate_limit_reason(error_text)
        with self._lock:
            entered_new_window = pool_key not in self._entries
            record = {
                "cooldown_until": _fmt_iso_utc(until_utc),
                "reason": clean_reason,
                "hit_at": _fmt_iso_utc(now_utc),
                "source_model": str(model or ""),
            }
            self._entries[pool_key] = record
            self._persist_locked()
            return dict(record, pool_key=pool_key), entered_new_window

    def record_success(self, pool_key: str) -> bool:
        with self._lock:
            existed = self._entries.pop(pool_key, None) is not None
            if existed:
                self._persist_locked()
            return existed

    def is_pool_available(self, pool_key: str) -> bool:
        """Read-only check whether a pool is ready or available for a half-open probe."""
        with self._lock:
            entry = self._entries.get(pool_key)
            if entry is None:
                return True
            until_dt = _parse_iso_utc(entry.get("cooldown_until"))
            if until_dt is None:
                return True
            if self._now_utc() < until_dt:
                return False
            return pool_key not in self._probing_pools

    def try_acquire_pool(self, pool_key: str) -> tuple[str, dict[str, Any] | None]:
        """Check pool state before execution.

        Returns `(state, entry)` where `state` is one of:
        - `"ready"`: pool is healthy
        - `"cooling"`: pool is actively cooling down (skip)
        - `"probing"`: pool expired and another thread is already running the half-open probe (skip)
        - `"half_open"`: pool expired and caller acquired the single half-open probe slot
          (caller MUST call `release_probe(pool_key)` in a `finally` block)
        """
        with self._lock:
            entry = self._entries.get(pool_key)
            if entry is None:
                return "ready", None
            until_dt = _parse_iso_utc(entry.get("cooldown_until"))
            if until_dt is None:
                self._entries.pop(pool_key, None)
                self._persist_locked()
                return "ready", None
            if self._now_utc() < until_dt:
                return "cooling", dict(entry, pool_key=pool_key)
            if pool_key in self._probing_pools:
                return "probing", dict(entry, pool_key=pool_key)
            self._probing_pools.add(pool_key)
            return "half_open", dict(entry, pool_key=pool_key)

    def release_probe(self, pool_key: str) -> None:
        with self._lock:
            self._probing_pools.discard(pool_key)

    def earliest_cooling_candidate(self, candidates: list[RoleConfig]) -> RoleConfig | None:
        if not candidates:
            return None
        with self._lock:
            best_cand: RoleConfig | None = None
            best_until: datetime | None = None
            for cand in candidates:
                pk = quota_pool_key(cand.cli, cand.model)
                entry = self._entries.get(pk)
                until_dt = _parse_iso_utc(entry.get("cooldown_until")) if entry else None
                if until_dt is None:
                    until_dt = datetime.min.replace(tzinfo=timezone.utc)
                if best_until is None or until_dt < best_until:
                    best_until = until_dt
                    best_cand = cand
            return best_cand

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            now_utc = self._now_utc()
            active: list[tuple[datetime, dict[str, Any]]] = []
            for pool_key, entry in self._entries.items():
                until_dt = _parse_iso_utc(entry.get("cooldown_until"))
                if until_dt is None or until_dt <= now_utc:
                    continue
                remaining = max(0, int((until_dt - now_utc).total_seconds()))
                active.append(
                    (
                        until_dt,
                        {
                            "pool_key": pool_key,
                            "cooldown_until": entry["cooldown_until"],
                            "remaining_sec": remaining,
                            "reason": entry.get("reason", ""),
                            "hit_at": entry.get("hit_at", ""),
                            "source_model": entry.get("source_model", ""),
                        },
                    )
                )
            active.sort(key=lambda pair: pair[0])
            return [item for _, item in active]

    def clear_pool(self, pool_key: str) -> bool:
        with self._lock:
            existed = self._entries.pop(pool_key, None) is not None
            self._probing_pools.discard(pool_key)
            if existed:
                self._persist_locked()
            return existed

    def clear_all(self) -> int:
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._probing_pools.clear()
            self._persist_locked()
            return count


@dataclass
class TokenUsage:
    input_tokens: int = 0
    uncached_input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0

    @property
    def non_cached_tokens(self) -> int:
        return max(0, int(self.uncached_input_tokens) + int(self.cache_write_tokens) + int(self.output_tokens))

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        if not isinstance(other, TokenUsage):
            return NotImplemented
        return _make_token_usage(
            uncached_input=self.uncached_input_tokens + other.uncached_input_tokens,
            cached_input=self.cached_input_tokens + other.cached_input_tokens,
            cache_write=self.cache_write_tokens + other.cache_write_tokens,
            output=self.output_tokens + other.output_tokens,
            reasoning=self.reasoning_tokens + other.reasoning_tokens,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": int(self.input_tokens),
            "uncached_input_tokens": int(self.uncached_input_tokens),
            "cached_input_tokens": int(self.cached_input_tokens),
            "cache_write_tokens": int(self.cache_write_tokens),
            "output_tokens": int(self.output_tokens),
            "reasoning_tokens": int(self.reasoning_tokens),
            "total_tokens": int(self.total_tokens),
            "non_cached_tokens": self.non_cached_tokens,
        }


def _safe_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _make_token_usage(
    *,
    uncached_input: int = 0,
    cached_input: int = 0,
    cache_write: int = 0,
    output: int = 0,
    reasoning: int = 0,
) -> TokenUsage:
    u_in = _safe_int(uncached_input)
    c_in = _safe_int(cached_input)
    c_wr = _safe_int(cache_write)
    out = _safe_int(output)
    reas = _safe_int(reasoning)
    total_in = u_in + c_in + c_wr
    return TokenUsage(
        input_tokens=total_in,
        uncached_input_tokens=u_in,
        cached_input_tokens=c_in,
        cache_write_tokens=c_wr,
        output_tokens=out,
        reasoning_tokens=reas,
        total_tokens=total_in + out,
    )


_LOG_PREFIX_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\s+([A-Z]+)\]\s?(.*)$")
_APP_SERVER_THREAD_RE = re.compile(r"app-server\s+thread=(\S+)")
_TOK_TOTAL_RE = re.compile(r'"total"\s*:\s*(\{[^{}]+\})')
_OTEL_EVENT_COMPLETED_RE = re.compile(r'\bevent\.kind="?response\.completed"?(?:\s|$)')
_OTEL_TS_RE = re.compile(r'\bevent\.timestamp="?([^\s"]+)"?')
_OTEL_INT_FIELDS = {
    "input": re.compile(r'\binput_token_count="?(\d+)"?'),
    "output": re.compile(r'\boutput_token_count="?(\d+)"?'),
    "cached": re.compile(r'\bcached_token_count="?(\d+)"?'),
    "cache_write": re.compile(r'\bcache_write_token_count="?(\d+)"?'),
    "reasoning": re.compile(r'\breasoning_token_count="?(\d+)"?'),
}
_CODEX_TOK_KEYS = (
    "inputTokens",
    "cachedInputTokens",
    "cacheWriteInputTokens",
    "outputTokens",
    "reasoningOutputTokens",
)


def _extract_codex_tok_map(obj: dict[str, Any]) -> dict[str, int]:
    return {k: _safe_int(obj.get(k)) for k in _CODEX_TOK_KEYS}


def _codex_delta_to_usage(delta: dict[str, int]) -> TokenUsage:
    cached = _safe_int(delta.get("cachedInputTokens"))
    cache_write = _safe_int(delta.get("cacheWriteInputTokens"))
    raw_in = _safe_int(delta.get("inputTokens"))
    uncached = max(0, raw_in - cached - cache_write)
    return _make_token_usage(
        uncached_input=uncached,
        cached_input=cached,
        cache_write=cache_write,
        output=_safe_int(delta.get("outputTokens")),
        reasoning=_safe_int(delta.get("reasoningOutputTokens")),
    )


def _usage_from_agy_or_claude(usage_obj: dict[str, Any]) -> TokenUsage:
    if not isinstance(usage_obj, dict):
        return TokenUsage()
    uncached = _safe_int(usage_obj.get("input_tokens"))
    cached = _safe_int(
        usage_obj.get("cache_read_tokens")
        if usage_obj.get("cache_read_tokens") is not None
        else usage_obj.get("cache_read_input_tokens")
    )
    cache_write = _safe_int(
        usage_obj.get("cache_write_tokens")
        if usage_obj.get("cache_write_tokens") is not None
        else usage_obj.get("cache_creation_input_tokens")
    )
    output = _safe_int(usage_obj.get("output_tokens"))
    reasoning = _safe_int(
        usage_obj.get("thinking_tokens")
        if usage_obj.get("thinking_tokens") is not None
        else usage_obj.get("reasoning_tokens")
    )
    return _make_token_usage(
        uncached_input=uncached,
        cached_input=cached,
        cache_write=cache_write,
        output=output,
        reasoning=reasoning,
    )


def parse_live_log_usage(
    live_log: Path,
    cli: str,
    *,
    thread_baselines: dict[str, dict[str, int]] | None = None,
) -> tuple[TokenUsage, str]:
    """Parse native CLI token usage from a `.live.log` file with zero extra LLM calls.

    Returns `(usage, source)` where `source` is `"live"` for exact measurements or
    `"backfill_estimated"` when falling back to truncated legacy `[TOK]` lines.
    """
    if not live_log or not live_log.is_file():
        return TokenUsage(), "live"
    try:
        lines = live_log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return TokenUsage(), "live"

    cli_norm = str(cli or "").strip().lower()
    if cli_norm == "codex":
        thread_id: str | None = None
        tok_payloads: list[str] = []
        for line in lines:
            m_pref = _LOG_PREFIX_RE.match(line)
            if m_pref:
                tag = m_pref.group(2)
                payload = m_pref.group(3)
                if tag == "SYS" and thread_id is None:
                    m_thr = _APP_SERVER_THREAD_RE.search(payload)
                    if m_thr:
                        thread_id = m_thr.group(1)
                elif tag == "TOK":
                    tok_payloads.append(payload)

        if tok_payloads:
            first_total: dict[str, int] | None = None
            first_last: dict[str, int] | None = None
            latest_total: dict[str, int] | None = None
            for raw_tok in tok_payloads:
                parsed: dict[str, Any] | None = None
                try:
                    obj = json.loads(raw_tok)
                    if isinstance(obj, dict):
                        parsed = obj
                except json.JSONDecodeError:
                    parsed = None

                cur_total: dict[str, int] | None = None
                cur_last: dict[str, int] | None = None
                if parsed is not None:
                    if isinstance(parsed.get("total"), dict):
                        cur_total = _extract_codex_tok_map(parsed["total"])
                    if isinstance(parsed.get("last"), dict):
                        cur_last = _extract_codex_tok_map(parsed["last"])
                else:
                    m_tot = _TOK_TOTAL_RE.search(raw_tok)
                    if m_tot:
                        try:
                            tot_obj = json.loads(m_tot.group(1))
                            if isinstance(tot_obj, dict):
                                cur_total = _extract_codex_tok_map(tot_obj)
                        except json.JSONDecodeError:
                            cur_total = None

                if cur_total is None:
                    continue
                if first_total is None:
                    first_total = cur_total
                    first_last = cur_last
                if latest_total is None:
                    latest_total = dict(cur_total)
                else:
                    for k in _CODEX_TOK_KEYS:
                        latest_total[k] = max(latest_total[k], cur_total[k])

            if latest_total is None:
                return TokenUsage(), "live"

            if first_total is not None and first_last is not None:
                baseline = {k: max(0, first_total[k] - first_last[k]) for k in _CODEX_TOK_KEYS}
                delta = {k: max(0, latest_total[k] - baseline[k]) for k in _CODEX_TOK_KEYS}
                if thread_baselines is not None and thread_id:
                    thread_baselines[thread_id] = dict(latest_total)
                return _codex_delta_to_usage(delta), "live"

            # Legacy truncated `[TOK]` line fallback (missing complete `last` object)
            prev = (
                thread_baselines.get(thread_id)
                if (thread_baselines is not None and thread_id)
                else None
            )
            if prev is not None:
                delta = {k: max(0, latest_total[k] - _safe_int(prev.get(k))) for k in _CODEX_TOK_KEYS}
            else:
                delta = dict(latest_total)
            if thread_baselines is not None and thread_id:
                thread_baselines[thread_id] = dict(latest_total)
            return _codex_delta_to_usage(delta), "backfill_estimated"

        # `codex exec` via `codex_otel.trace_safe`
        seen_events: set[tuple[str, int, int]] = set()
        acc = TokenUsage()
        for line in lines:
            if "codex_otel.trace_safe" not in line or "codex_otel.log_only" in line:
                continue
            if "error.message=" in line:
                continue
            if not _OTEL_EVENT_COMPLETED_RE.search(line):
                continue
            m_in = _OTEL_INT_FIELDS["input"].search(line)
            m_out = _OTEL_INT_FIELDS["output"].search(line)
            if not m_in or not m_out:
                continue
            inp = _safe_int(m_in.group(1))
            out = _safe_int(m_out.group(1))
            # Skip startup websocket warmup events (e.g. input_token_count=2, output_token_count=0)
            if out == 0:
                continue
            m_ts = _OTEL_TS_RE.search(line)
            if m_ts:
                ts_key = m_ts.group(1)
            else:
                m_pref = _LOG_PREFIX_RE.match(line)
                ts_key = m_pref.group(1) if m_pref else ""
            dedup_key = (ts_key, inp, out)
            if dedup_key in seen_events:
                continue
            seen_events.add(dedup_key)
            m_cached = _OTEL_INT_FIELDS["cached"].search(line)
            m_cw = _OTEL_INT_FIELDS["cache_write"].search(line)
            m_reas = _OTEL_INT_FIELDS["reasoning"].search(line)
            cached = _safe_int(m_cached.group(1)) if m_cached else 0
            cache_write = _safe_int(m_cw.group(1)) if m_cw else 0
            reasoning = _safe_int(m_reas.group(1)) if m_reas else 0
            uncached = max(0, inp - cached - cache_write)
            acc = acc + _make_token_usage(
                uncached_input=uncached,
                cached_input=cached,
                cache_write=cache_write,
                output=out,
                reasoning=reasoning,
            )
        return acc, "live"

    if cli_norm == "agy":
        last_usage: TokenUsage | None = None
        for line in lines:
            m_pref = _LOG_PREFIX_RE.match(line)
            if m_pref:
                if m_pref.group(2) != "OUT":
                    continue
                payload = m_pref.group(3).strip()
            else:
                payload = line.strip()
            if not payload.startswith("{") or '"usage"' not in payload:
                continue
            try:
                ev = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            usage_obj = None
            if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
                usage_obj = ev["result"].get("usage")
            elif isinstance(ev.get("usage"), dict):
                usage_obj = ev.get("usage")
            if isinstance(usage_obj, dict):
                parsed_u = _usage_from_agy_or_claude(usage_obj)
                if parsed_u.total_tokens > 0:
                    last_usage = parsed_u
        return (last_usage or TokenUsage()), "live"

    if cli_norm == "claude":
        out_lines: list[str] = []
        last_usage = None
        for line in lines:
            m_pref = _LOG_PREFIX_RE.match(line)
            if m_pref:
                if m_pref.group(2) != "OUT":
                    continue
                payload = m_pref.group(3)
            else:
                payload = line
            out_lines.append(payload)
            stripped = payload.strip()
            if stripped.startswith("{") and '"usage"' in stripped:
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                    parsed_u = _usage_from_agy_or_claude(obj["usage"])
                    if parsed_u.total_tokens > 0:
                        last_usage = parsed_u
        if last_usage is not None:
            return last_usage, "live"
        joined = "\n".join(out_lines).strip()
        if joined and '"usage"' in joined:
            try:
                obj = _extract_json_object(joined)
                if isinstance(obj.get("usage"), dict):
                    return _usage_from_agy_or_claude(obj["usage"]), "live"
            except (ValueError, json.JSONDecodeError):
                pass
        return TokenUsage(), "live"

    return TokenUsage(), "live"


def _allocate_live_log(task_log_dir: Path, stamp: str, stage: str, cli: str) -> Path:
    """Allocate a unique `.live.log` path even when retries occur within the same second."""
    base = f"{stamp}-{stage}-{cli}"
    candidate = task_log_dir / f"{base}.live.log"
    seq = 1
    while candidate.exists():
        seq += 1
        candidate = task_log_dir / f"{base}-{seq}.live.log"
    return candidate


@dataclass
class RunResult:
    data: dict[str, Any]
    raw_output: str
    duration_sec: float
    cli: str
    model: str
    effort: str
    session_id: str | None = None
    readonly_violation: ReadOnlyViolation | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)


class ProcessRegistry:
    """Tracks active subprocesses and cancel hooks by task_id so `stop`/`cancel` terminates immediately."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._cancel_hooks: dict[str, list[Callable[[], None]]] = {}
        self._cancelled: set[str] = set()
        self._activities: dict[str, dict[str, Any]] = {}

    def set_activity(
        self,
        task_id: str,
        *,
        stage: str | None = None,
        step_label: str | None = None,
        cli: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        activity: str = "",
    ) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_mono = time.monotonic()
        with self._lock:
            self._activities[task_id] = {
                "stage": canonical_stage(stage or step_label) if (stage or step_label) else None,
                "step_label": str(step_label or stage or "").strip() or None,
                "cli": str(cli or "").strip() or None,
                "model": str(model or "").strip() or None,
                "effort": str(effort or "").strip() or None,
                "activity": str(activity or "").strip(),
                "started_at": now_iso,
                "updated_at": now_iso,
                "started_mono": now_mono,
            }

    def update_activity(
        self,
        task_id: str,
        activity: str,
        *,
        stage: str | None = None,
        step_label: str | None = None,
    ) -> None:
        text = str(activity or "").strip()
        if not text and stage is None and step_label is None:
            return
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_mono = time.monotonic()
        with self._lock:
            entry = self._activities.get(task_id)
            if entry is None:
                entry = {
                    "stage": canonical_stage(stage or step_label) if (stage or step_label) else None,
                    "step_label": str(step_label or stage or "").strip() or None,
                    "cli": None,
                    "model": None,
                    "effort": None,
                    "activity": text,
                    "started_at": now_iso,
                    "updated_at": now_iso,
                    "started_mono": now_mono,
                }
                self._activities[task_id] = entry
            else:
                if text:
                    entry["activity"] = text
                if stage is not None:
                    entry["stage"] = canonical_stage(stage)
                if step_label is not None:
                    entry["step_label"] = str(step_label).strip() or None
                entry["updated_at"] = now_iso

    def clear_activity(self, task_id: str) -> None:
        with self._lock:
            self._activities.pop(task_id, None)

    def _serialize_activity(self, entry: dict[str, Any], now_mono: float) -> dict[str, Any]:
        started_mono = float(entry.get("started_mono") or now_mono)
        return {
            "stage": entry.get("stage"),
            "step_label": entry.get("step_label"),
            "cli": entry.get("cli"),
            "model": entry.get("model"),
            "effort": entry.get("effort"),
            "activity": entry.get("activity") or "",
            "started_at": entry.get("started_at"),
            "updated_at": entry.get("updated_at"),
            "elapsed_sec": max(0.0, round(now_mono - started_mono, 1)),
        }

    def get_activity(self, task_id: str) -> dict[str, Any] | None:
        now_mono = time.monotonic()
        with self._lock:
            entry = self._activities.get(task_id)
            if entry is None:
                return None
            return self._serialize_activity(entry, now_mono)

    def snapshot_activities(self) -> dict[str, dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            return {
                tid: self._serialize_activity(entry, now_mono)
                for tid, entry in self._activities.items()
            }

    def clear_cancel(self, task_id: str) -> None:
        with self._lock:
            self._cancelled.discard(task_id)

    def is_cancelled(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._cancelled

    def register(self, task_id: str, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            if task_id in self._cancelled:
                _kill_pg(proc)
                raise CancelledError(f"Task {task_id} was cancelled")
            self._procs[task_id] = proc

    def unregister(self, task_id: str, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            if self._procs.get(task_id) is proc:
                self._procs.pop(task_id, None)

    def register_cancel_hook(self, task_id: str, hook: Callable[[], None]) -> None:
        call_now = False
        with self._lock:
            if task_id in self._cancelled:
                call_now = True
            else:
                self._cancel_hooks.setdefault(task_id, []).append(hook)
        if call_now:
            try:
                hook()
            except Exception:
                log.exception("Cancel hook failed for %s", task_id)

    def unregister_cancel_hook(self, task_id: str, hook: Callable[[], None]) -> None:
        with self._lock:
            hooks = self._cancel_hooks.get(task_id)
            if not hooks:
                return
            self._cancel_hooks[task_id] = [h for h in hooks if h is not hook]
            if not self._cancel_hooks[task_id]:
                self._cancel_hooks.pop(task_id, None)

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            self._cancelled.add(task_id)
            self._activities.pop(task_id, None)
            proc = self._procs.pop(task_id, None)
            hooks = list(self._cancel_hooks.get(task_id) or ())
        triggered = False
        if proc is not None:
            _kill_pg(proc)
            triggered = True
        for hook in hooks:
            triggered = True
            try:
                hook()
            except Exception:
                log.exception("Cancel hook failed for %s", task_id)
        return triggered


def _kill_pg(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        pass


_AGY_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")


def _resolve_agy_model(model: str, effort: str) -> tuple[str, str | None]:
    """Handle agy models that encode effort in the model ID (e.g. claude-opus-5-5-high, gemini-4-neon-high).

    Clamps unsupported effort tiers (e.g. claude-opus-5-5 maxes out at `high`, not `xhigh`).
    """
    eff = effort
    if (model.startswith("claude-") or model.startswith("gemini-4-carbon")) and eff in ("xhigh", "max"):
        eff = "high"
    if _AGY_EFFORT_SUFFIX.search(model):
        return _AGY_EFFORT_SUFFIX.sub(f"-{eff}", model), None
    if model.startswith(("gemini-4-", "gemini-3.8-", "claude-")):
        return f"{model}-{eff}", None
    return model, eff


def _extract_json_object(text: str) -> dict[str, Any]:
    """Robustly parse JSON object from CLI stdout (direct JSON or fenced block)."""
    stripped = text.strip()
    if not stripped:
        raise ValueError("Empty model output")
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Look for ```json ... ``` blocks (take the last valid one)
    matches = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    for block in reversed(matches):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # Fallback: slice outermost braces
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(stripped[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Could not parse JSON object from output: {stripped[:400]}")


def build_subprocess_env(cfg: AppConfig) -> dict[str, str]:
    import sys

    env = dict(os.environ)
    path_parts = [p for p in (cfg.env_path, env.get("PATH", "")) if p]
    runtime_bin = str(Path(sys.executable).parent)
    if runtime_bin and runtime_bin not in ":".join(path_parts).split(":"):
        path_parts.append(runtime_bin)
    env["PATH"] = ":".join(path_parts)
    # Keep Go / Swift / Clang caches inside /tmp so Codex workspace-write sandbox can run tests cleanly
    env.setdefault("GOCACHE", "/tmp/devflow-gocache")
    env.setdefault("CLANG_MODULE_CACHE_PATH", "/tmp/devflow-clang-cache")
    env.setdefault("SWIFTPM_MODULECACHE_OVERRIDE", "/tmp/devflow-swift-cache")
    env.setdefault("XDG_CACHE_HOME", "/tmp/devflow-xdg-cache")
    env.update(cfg.proxy.as_env())
    return env


def detect_host_capabilities(cfg: AppConfig) -> dict[str, Any]:
    """Detect the host platform and common build/test/acceptance tools available to the pipeline."""
    env = build_subprocess_env(cfg)
    path = env.get("PATH", "")
    tools = (
        "git",
        "python3",
        "pytest",
        "go",
        "node",
        "npm",
        "curl",
        "swift",
        "xcodebuild",
        "docker",
        "podman",
        "cargo",
        "rustc",
        "make",
    )
    available = [tool for tool in tools if shutil.which(tool, path=path)]
    browsers: list[str] = []
    for candidate in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(candidate, path=path)
        if found and found not in browsers:
            browsers.append(found)
    for app_bin in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if Path(app_bin).is_file() and app_bin not in browsers:
            browsers.append(app_bin)
    return {
        "os": platform.system(),
        "arch": platform.machine(),
        "available": available,
        "missing": [tool for tool in tools if tool not in available],
        "browsers": browsers,
    }


def format_host_capabilities(caps: dict[str, Any]) -> str:
    """Render host capability data as a concise Chinese summary for model prompts."""
    os_name = caps.get("os", "unknown")
    arch = caps.get("arch", "unknown")
    available = ", ".join(str(x) for x in caps.get("available", [])) or "无"
    missing = ", ".join(str(x) for x in caps.get("missing", [])) or "无"
    lines = [
        f"- 宿主机系统：{os_name} ({arch})",
        f"- 可用工具：{available}",
        f"- 未安装工具：{missing}",
    ]
    if "browsers" in caps:
        browsers = ", ".join(str(x) for x in caps.get("browsers", [])) or "无"
        lines.append(f"- 可用无头浏览器：{browsers}")
    return "\n".join(lines)


class CLIRunner:
    def __init__(
        self,
        cfg: AppConfig,
        registry: ProcessRegistry,
        *,
        codex_app_server: Any = None,
        usage_recorder: Callable[..., None] | None = None,
        cooldowns: PoolCooldownTracker | None = None,
    ) -> None:
        self.cfg = cfg
        self.registry = registry
        self._app_server_lock = threading.Lock()
        self._codex_app_server = codex_app_server
        self.usage_recorder = usage_recorder
        self.cooldowns = cooldowns if cooldowns is not None else PoolCooldownTracker()
        self._attempt_usage_tls = threading.local()

    def _resolve_codex_backend(self) -> str:
        env_override = os.environ.get("DEVFLOW_CODEX_BACKEND", "").strip().lower()
        if env_override in {"exec", "app_server"}:
            return env_override
        val = str(getattr(self.cfg.pipeline, "codex_backend", "exec")).strip().lower()
        return val if val in {"exec", "app_server"} else "exec"

    def _get_codex_app_server(self) -> Any:
        with self._app_server_lock:
            if self._codex_app_server is None:
                from .codex_app_server import CodexAppServerBackend

                self._codex_app_server = CodexAppServerBackend(self.cfg, self.registry)
            return self._codex_app_server

    def run_structured(
        self,
        *,
        task_id: str,
        stage: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema: dict[str, Any],
        cwd: Path,
        add_dirs: list[Path] | None = None,
        read_only: bool = False,
        on_failover: Callable[[RoleConfig, RoleConfig, str], None] | None = None,
        resume_session_id: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
        images: list[Path] | None = None,
    ) -> RunResult:
        guard: ReadOnlyGuard | None = None
        if read_only:
            guard = ReadOnlyGuard.capture(
                [cwd, *(add_dirs or [])],
                skip_dirs=[self.cfg.attachments_dir],
                env=build_subprocess_env(self.cfg),
            )
        active_role_cfg = role_cfg
        final_result: RunResult | None = None

        candidates = [role_cfg, *role_cfg.fallback]
        last_cap_err: Exception | None = None
        last_rate_limit_err: ModelRateLimitError | None = None
        rate_limited_pools: set[str] = set()
        pool_rate_limit_info: dict[str, tuple[dict[str, Any], bool]] = {}
        any_progress = False
        max_consec_no_progress = 2
        no_progress_backoffs = (15,)
        progress_cooldown_sec = 8
        max_total_resumes = 40
        primary_comeback_cooldown_sec = 60

        def _run_candidate(
            idx: int,
            candidate: RoleConfig,
            *,
            stage_prefix: str,
            initial_sid: str | None,
            record_session: bool,
        ) -> RunResult | None:
            nonlocal any_progress, last_cap_err, last_rate_limit_err, active_role_cfg
            active_role_cfg = candidate
            same_model_sid: str | None = initial_sid
            consec_no_progress = 0
            total_resumes = 0
            cand_pool = quota_pool_key(candidate.cli, candidate.model)
            while True:
                stage_label = stage_prefix if total_resumes == 0 else f"{stage_prefix}-r{total_resumes}"
                run_prompt = (
                    "刚才请求因上游瞬时满载中断，请直接从当前断点继续完成剩余工作，最后输出严格 JSON。"
                    if (total_resumes > 0 and same_model_sid)
                    else prompt
                )
                try:
                    res = self._run_once(
                        task_id=task_id,
                        stage=stage_label,
                        isolate_release=(stage == "release"),
                        role_cfg=candidate,
                        prompt=run_prompt,
                        schema=schema,
                        cwd=cwd,
                        add_dirs=add_dirs,
                        read_only=read_only,
                        resume_session_id=same_model_sid,
                        on_session_id=on_session_id if record_session else None,
                        on_heartbeat=on_heartbeat,
                        images=images if total_resumes == 0 else None,
                    )
                    self.cooldowns.record_success(cand_pool)
                    return res
                except ModelRateLimitError as exc:
                    # Account/pool 429 or retry-limit exhaustion: stop immediately for this quota pool
                    # to avoid hammering the same provider/pool with retry storms.
                    last_rate_limit_err = exc
                    any_progress = any_progress or exc.had_progress
                    rate_limited_pools.add(cand_pool)
                    entry, entered_new = self.cooldowns.record_rate_limit(
                        candidate.cli,
                        candidate.model,
                        str(exc),
                        getattr(self.cfg, "pipeline", None),
                    )
                    pool_rate_limit_info[cand_pool] = (entry, entered_new)
                    log.warning(
                        "Upstream rate limit hit on %s/%s (pool=%s, progress=%s, cooldown_until=%s, new_window=%s); halting same-pool retries: %s",
                        candidate.cli, candidate.model, cand_pool, exc.had_progress,
                        entry.get("cooldown_until"), entered_new, exc,
                    )
                    return None
                except ModelCapacityError as exc:
                    last_cap_err = exc
                    any_progress = any_progress or exc.had_progress
                    if exc.session_id and candidate.cli == "codex":
                        same_model_sid = exc.session_id
                    if exc.had_progress:
                        consec_no_progress = 0
                        wait_sec = progress_cooldown_sec
                    else:
                        consec_no_progress += 1
                        wait_sec = no_progress_backoffs[min(consec_no_progress - 1, len(no_progress_backoffs) - 1)]

                    # Retry SAME model after stepped cooldown (using `codex exec resume` to keep context & KV cache)
                    if (
                        candidate.cli == "codex"
                        and same_model_sid
                        and consec_no_progress < max_consec_no_progress
                        and total_resumes < max_total_resumes
                    ):
                        total_resumes += 1
                        log.warning(
                            "Transient capacity hit on %s/%s (progress=%s, consec_miss=%d/%d, resume=%d/%d); "
                            "cooling down %ss and resuming session %s",
                            candidate.cli, candidate.model, exc.had_progress,
                            consec_no_progress, max_consec_no_progress,
                            total_resumes, max_total_resumes, wait_sec, same_model_sid,
                        )
                        if self.registry.is_cancelled(task_id):
                            raise CancelledError(f"Task {task_id} cancelled during cooldown")
                        time.sleep(wait_sec)
                        if self.registry.is_cancelled(task_id):
                            raise CancelledError(f"Task {task_id} cancelled during cooldown")
                        continue
                    return None
                except RuntimeError as exc:
                    msg_l = str(exc).lower()
                    if (
                        same_model_sid
                        and candidate.cli == "codex"
                        and ("thread/resume" in msg_l or "already has an active writer" in msg_l)
                    ):
                        log.warning(
                            "Codex resume failed for session %s (%s); falling back to a fresh session on %s/%s",
                            same_model_sid, exc, candidate.cli, candidate.model,
                        )
                        same_model_sid = None
                        continue
                    raise

        prev_usage_sink = getattr(self._attempt_usage_tls, "sink", None)
        attempt_usages: list[TokenUsage] = []
        self._attempt_usage_tls.sink = attempt_usages
        attempted_any = False
        skipped_cooling_candidates: list[RoleConfig] = []
        try:
            for idx, candidate in enumerate(candidates):
                cand_pool = quota_pool_key(candidate.cli, candidate.model)
                if cand_pool in rate_limited_pools:
                    continue
                pool_state, pool_entry = self.cooldowns.try_acquire_pool(cand_pool)
                if pool_state in ("cooling", "probing"):
                    skipped_cooling_candidates.append(candidate)
                    log.info(
                        "Skipping %s/%s (pool=%s, state=%s, cooldown_until=%s) for task=%s stage=%s",
                        candidate.cli, candidate.model, cand_pool, pool_state,
                        (pool_entry or {}).get("cooldown_until"), task_id, stage,
                    )
                    continue
                attempted_any = True
                stage_prefix = stage if idx == 0 else f"{stage}-fb{idx}"
                try:
                    res = _run_candidate(
                        idx,
                        candidate,
                        stage_prefix=stage_prefix,
                        initial_sid=resume_session_id if idx == 0 else None,
                        record_session=(idx == 0),
                    )
                finally:
                    if pool_state == "half_open":
                        self.cooldowns.release_probe(cand_pool)
                if res is not None:
                    if attempt_usages:
                        total_usage = TokenUsage()
                        for u in attempt_usages:
                            total_usage = total_usage + u
                        res.usage = total_usage
                    final_result = res
                    return res

                nxt = next(
                    (
                        c for c in candidates[idx + 1 :]
                        if quota_pool_key(c.cli, c.model) not in rate_limited_pools
                        and self.cooldowns.is_pool_available(quota_pool_key(c.cli, c.model))
                    ),
                    None,
                )
                if nxt is not None:
                    if cand_pool in rate_limited_pools:
                        rl_entry, entered_new = pool_rate_limit_info.get(cand_pool, ({}, False))
                        reason_text = format_pool_cooldown_reason(rl_entry) if rl_entry else str(last_rate_limit_err)
                        log.warning(
                            "Quota pool %s cooled on %s/%s (new_window=%s); failing over to %s/%s (%s)",
                            cand_pool, candidate.cli, candidate.model, entered_new, nxt.cli, nxt.model, nxt.effort,
                        )
                        if entered_new and on_failover is not None:
                            try:
                                on_failover(candidate, nxt, reason_text)
                            except Exception:
                                log.exception("on_failover callback failed")
                    else:
                        log.warning(
                            "Model capacity exhausted on %s/%s (%s); failing over to %s/%s (%s)",
                            candidate.cli, candidate.model, last_cap_err, nxt.cli, nxt.model, nxt.effort,
                        )
                        if on_failover is not None:
                            try:
                                on_failover(candidate, nxt, str(last_cap_err))
                            except Exception:
                                log.exception("on_failover callback failed")
                    continue

            # All candidate pools are currently cooling/probing: pick the pool with earliest
            # cooldown_until and attempt once as a last-resort fallback.
            if not attempted_any and skipped_cooling_candidates:
                fallback_cand = self.cooldowns.earliest_cooling_candidate(candidates)
                if fallback_cand is not None:
                    fb_pool = quota_pool_key(fallback_cand.cli, fallback_cand.model)
                    log.warning(
                        "All candidate pools are in cooldown for task=%s stage=%s; attempting earliest-expiring pool %s (%s/%s)",
                        task_id, stage, fb_pool, fallback_cand.cli, fallback_cand.model,
                    )
                    res = _run_candidate(
                        0,
                        fallback_cand,
                        stage_prefix=f"{stage}-cooldown-fallback",
                        initial_sid=None,
                        record_session=(fallback_cand == candidates[0]),
                    )
                    if res is not None:
                        if attempt_usages:
                            total_usage = TokenUsage()
                            for u in attempt_usages:
                                total_usage = total_usage + u
                            res.usage = total_usage
                        final_result = res
                        return res
                    if last_rate_limit_err is not None:
                        last_rate_limit_err.had_progress = any_progress
                        raise last_rate_limit_err
                    assert last_cap_err is not None
                    if isinstance(last_cap_err, ModelCapacityError):
                        last_cap_err.had_progress = any_progress
                    raise last_cap_err

            # If all codex candidates hit single-model capacity (NOT 429 rate-limit),
            # cool down once and give the top preferred model one comeback pass.
            primary_pool = quota_pool_key(role_cfg.cli, role_cfg.model)
            if (
                role_cfg.cli == "codex"
                and primary_pool not in rate_limited_pools
                and self.cooldowns.is_pool_available(primary_pool)
                and last_cap_err is not None
                and len(candidates) > 1
            ):
                primary = candidates[0]
                log.warning(
                    "All %d codex candidates hit capacity; cooling down %ss before one comeback pass on primary %s/%s (%s)",
                    len(candidates), primary_comeback_cooldown_sec, primary.cli, primary.model, primary.effort,
                )
                if self.registry.is_cancelled(task_id):
                    raise CancelledError(f"Task {task_id} cancelled during primary comeback cooldown")
                time.sleep(primary_comeback_cooldown_sec)
                if self.registry.is_cancelled(task_id):
                    raise CancelledError(f"Task {task_id} cancelled during primary comeback cooldown")
                if on_failover is not None:
                    try:
                        on_failover(
                            candidates[-1],
                            primary,
                            f"所有备选模型均遇满载，冷却 {primary_comeback_cooldown_sec}s 后回到首选模型再试一轮",
                        )
                    except Exception:
                        log.exception("on_failover callback failed")
                res = _run_candidate(
                    0,
                    primary,
                    stage_prefix=f"{stage}-comeback",
                    initial_sid=None,
                    record_session=True,
                )
                if res is not None:
                    if attempt_usages:
                        total_usage = TokenUsage()
                        for u in attempt_usages:
                            total_usage = total_usage + u
                        res.usage = total_usage
                    final_result = res
                    return res

            if last_rate_limit_err is not None:
                last_rate_limit_err.had_progress = any_progress
                raise last_rate_limit_err

            assert last_cap_err is not None
            if isinstance(last_cap_err, ModelCapacityError):
                # A later no-progress retry or fallback must not erase evidence that an
                # earlier attempt made real progress during this run_structured call.
                last_cap_err.had_progress = any_progress
            raise last_cap_err
        finally:
            self._attempt_usage_tls.sink = prev_usage_sink
            if guard is not None:
                violation = guard.verify_and_revert(
                    role=active_role_cfg.role,
                    cli=active_role_cfg.cli,
                    model=active_role_cfg.model,
                    stage=stage,
                )
                if violation is not None:
                    log.warning(
                        "Read-only violation reverted for task=%s stage=%s role=%s cli=%s model=%s dirs=%s paths=%s fully_reverted=%s",
                        task_id,
                        stage,
                        violation.role,
                        violation.cli,
                        violation.model,
                        violation.directories,
                        violation.paths,
                        violation.fully_reverted,
                    )
                    if final_result is not None:
                        final_result.readonly_violation = violation

    def _run_once(
        self,
        *,
        task_id: str,
        stage: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema: dict[str, Any],
        cwd: Path,
        add_dirs: list[Path] | None = None,
        isolate_release: bool = False,
        read_only: bool = False,
        resume_session_id: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
        images: list[Path] | None = None,
    ) -> RunResult:
        if self.registry.is_cancelled(task_id):
            raise CancelledError(f"Task {task_id} cancelled before {stage}")

        env = build_subprocess_env(self.cfg)
        started = time.monotonic()
        task_log_dir = self.cfg.logs_dir / task_id
        task_log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        live_log = _allocate_live_log(task_log_dir, stamp, stage, role_cfg.cli)
        log.info(
            "Starting %s stage=%s cli=%s model=%s effort=%s idle=%ss max=%ss resume=%s log=%s",
            task_id, stage, role_cfg.cli, role_cfg.model, role_cfg.effort,
            role_cfg.idle_timeout_sec, role_cfg.timeout_sec, resume_session_id or "-", live_log,
        )

        session_id: str | None = resume_session_id
        attempt_status = "error"
        attempt_usage = TokenUsage()
        self.registry.set_activity(
            task_id,
            stage=canonical_stage(stage),
            step_label=stage,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            activity="初始化模型会话",
        )
        try:
            with tempfile.TemporaryDirectory(prefix=f"devflow-{task_id}-{stage}-") as tmp:
                tmp_dir = Path(tmp)
                schema_file = tmp_dir / "schema.json"
                schema_file.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
                out_file = tmp_dir / "last_message.json"

                artifact_dir = None
                effective_add_dirs = list(add_dirs or [])
                if isolate_release:
                    if role_cfg.cli not in {"codex", "agy"}:
                        raise RuntimeError("发布验收需要支持目录写入隔离的 Codex 或 agy 后端")
                    artifact_dir = tmp_dir.resolve() / "artifacts"
                    artifact_dir.mkdir()
                    prompt += f"\n本次验收专用临时产物目录：{artifact_dir}"
                    if role_cfg.cli == "agy":
                        effective_add_dirs.append(artifact_dir)
                if role_cfg.cli == "agy":
                    raw, data, session_id = self._run_agy(
                        task_id=task_id,
                        role_cfg=role_cfg,
                        prompt=prompt,
                        schema_file=schema_file,
                        cwd=cwd,
                        add_dirs=effective_add_dirs,
                        read_only=read_only,
                        env=env,
                        live_log=live_log,
                        resume_session_id=resume_session_id,
                        on_session_id=on_session_id,
                        on_heartbeat=on_heartbeat,
                    )
                elif role_cfg.cli == "codex":
                    if self._resolve_codex_backend() == "app_server":
                        raw, data, session_id = self._get_codex_app_server().run_turn(
                            task_id=task_id,
                            role_cfg=role_cfg,
                            prompt=prompt,
                            schema=schema,
                            cwd=cwd,
                            read_only=read_only,
                            live_log=live_log,
                            resume_session_id=resume_session_id,
                            on_session_id=on_session_id,
                            on_heartbeat=on_heartbeat,
                            images=images,
                            artifact_dir=artifact_dir,
                        )
                    else:
                        raw, data, session_id = self._run_codex(
                            task_id=task_id,
                            role_cfg=role_cfg,
                            prompt=prompt,
                            schema_file=schema_file,
                            out_file=out_file,
                            cwd=cwd,
                            read_only=read_only,
                            env=env,
                            live_log=live_log,
                            resume_session_id=resume_session_id,
                            on_session_id=on_session_id,
                            on_heartbeat=on_heartbeat,
                            images=images,
                            artifact_dir=artifact_dir,
                        )
                elif role_cfg.cli == "claude":
                    raw, data = self._run_claude(
                        task_id=task_id,
                        role_cfg=role_cfg,
                        prompt=prompt,
                        schema_file=schema_file,
                        cwd=cwd,
                        add_dirs=add_dirs or [],
                        read_only=read_only,
                        env=env,
                        live_log=live_log,
                        on_heartbeat=on_heartbeat,
                    )
                else:
                    raise ValueError(f"Unsupported CLI backend: {role_cfg.cli}")
            attempt_status = "ok"
        except CancelledError:
            attempt_status = "cancelled"
            raise
        except TimeoutError:
            attempt_status = "timeout"
            raise
        except (ModelCapacityError, ModelRateLimitError):
            attempt_status = "capacity"
            raise
        finally:
            self.registry.clear_activity(task_id)
            duration_now = round(time.monotonic() - started, 1)
            attempt_usage, attempt_source = parse_live_log_usage(live_log, role_cfg.cli)
            sink = getattr(self._attempt_usage_tls, "sink", None)
            if isinstance(sink, list) and attempt_usage.total_tokens > 0:
                sink.append(attempt_usage)
            if attempt_usage.total_tokens > 0 and self.usage_recorder is not None:
                try:
                    self.usage_recorder(
                        task_id=task_id,
                        stage=stage,
                        step_label=stage,
                        cli=role_cfg.cli,
                        model=role_cfg.model,
                        effort=role_cfg.effort,
                        usage=attempt_usage,
                        duration_sec=duration_now,
                        status=attempt_status,
                        log_file=live_log.name,
                        source=attempt_source,
                    )
                except Exception:
                    log.exception("usage_recorder callback failed for %s stage=%s", task_id, stage)

        duration = round(time.monotonic() - started, 1)
        log.info("Finished %s stage=%s cli=%s model=%s effort=%s in %.1fs", task_id, stage, role_cfg.cli, role_cfg.model, role_cfg.effort, duration)
        transcript_json = live_log.with_name(live_log.name.removesuffix(".live.log") + ".json")
        transcript_json.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return RunResult(
            data=data,
            raw_output=raw,
            duration_sec=duration,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id=session_id,
            usage=attempt_usage,
        )

    def _exec(
        self,
        *,
        task_id: str,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        timeout_sec: int,
        idle_timeout_sec: int,
        heartbeat_sec: int,
        live_log: Path,
        stdin_text: str | None = None,
        on_line: Callable[[str, str], str | None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
    ) -> tuple[int, str, str]:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.registry.register(task_id, proc)
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        write_lock = threading.Lock()
        capacity_event = threading.Event()
        capacity_msg_box: list[str] = []
        rate_limit_event = threading.Event()
        rate_limit_msg_box: list[str] = []
        rate_limit_markers = (
            "429 too many requests",
            "usage_limit_reached",
            "exceeded retry limit",
            "too many requests",
            "rate_limit_exceeded",
            "resource_exhausted",
            "quota exceeded",
            "quota_exceeded",
            "usagelimitexceeded",
            "hit your usage limit",
            "individual quota reached",
        )
        capacity_markers = (
            "selected model is at capacity",
            "model_capacity_exhausted",
            "overloaded",
        )
        fatal_error_markers = (
            "is not supported when using codex",
            "invalid_api_key",
            "authentication",
            "401 unauthorized",
            "403 forbidden",
        )
        started = time.monotonic()
        activity_state: dict[str, Any] = {
            "last_at": started,
            "label": "初始化中",
            "events": 0,
            "had_progress": False,
        }

        log_fp = live_log.open("w", encoding="utf-8", buffering=1)
        cli_name = Path(argv[0]).name if argv else ""

        def _error_scan_text(tag: str, line: str) -> str | None:
            if cli_name == "agy" and tag == "OUT":
                stripped = line.strip()
                if stripped.startswith("{"):
                    try:
                        ev = json.loads(stripped)
                    except json.JSONDecodeError:
                        return line
                    if isinstance(ev, dict):
                        ev_type = ev.get("event")
                        if ev_type in ("init", "step_update"):
                            # Never mistake tool outputs or model prose for upstream capacity/429 errors.
                            return None
                        if ev_type == "result":
                            res_obj = ev.get("result") or {}
                            if isinstance(res_obj, dict) and res_obj.get("status") == "ERROR":
                                return str(res_obj.get("error") or "")
                            return None
            return line

        def _pump(stream, sink: list[str], tag: str) -> None:
            if stream is None:
                return
            try:
                for line in stream:
                    sink.append(line)
                    scan_text = _error_scan_text(tag, line)
                    lower = scan_text.lower() if scan_text else ""
                    is_rate_limit = bool(lower) and any(m in lower for m in rate_limit_markers)
                    is_sse_err = (
                        bool(lower)
                        and "event.kind=response.completed" in lower
                        and "error.message=" in lower
                        and not any(f in lower for f in fatal_error_markers)
                    )
                    is_cap = bool(lower) and (not is_rate_limit) and (
                        is_sse_err or any(m in lower for m in capacity_markers)
                    )
                    if is_rate_limit:
                        rate_limit_msg_box.append((scan_text or line).strip()[:600])
                        rate_limit_event.set()
                        if on_line is not None:
                            try:
                                on_line(tag, line)
                            except Exception:
                                pass
                    elif is_cap:
                        capacity_msg_box.append((scan_text or line).strip()[:600])
                        capacity_event.set()
                        if on_line is not None:
                            try:
                                on_line(tag, line)
                            except Exception:
                                pass
                    else:
                        made_progress = False
                        # Clear transient flags if the CLI recovered and produced a real turn/tool event
                        # Ignore the 2-token startup websocket warmup event (output_token_count=0)
                        if "tool_call_received" in line or (
                            "response.completed" in line
                            and "error.message=" not in line
                            and "output_token_count=0" not in line
                        ):
                            capacity_event.clear()
                            rate_limit_event.clear()
                            made_progress = True
                        label: str | None = None
                        if on_line is not None:
                            try:
                                label = on_line(tag, line)
                            except Exception:
                                label = None
                        elif "tool_call_received" in line or "tool_name=" in line:
                            m = re.search(r'tool_name="?([a-zA-Z0-9_.-]+)"?', line)
                            if m:
                                label = f"调用工具 {m.group(1)}"
                        elif "response.completed" in line:
                            label = "模型完成一轮响应"
                        with write_lock:
                            activity_state["last_at"] = time.monotonic()
                            activity_state["events"] += 1
                            if made_progress:
                                activity_state["had_progress"] = True
                            if label:
                                activity_state["label"] = label
                        if label:
                            self.registry.update_activity(task_id, label)
                    with write_lock:
                        log_fp.write(f"[{time.strftime('%H:%M:%S')} {tag}] {line}")
                        log_fp.flush()
            except Exception:
                pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, stdout_chunks, "OUT"), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, stderr_chunks, "ERR"), daemon=True)
        t_out.start()
        t_err.start()

        try:
            if stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text)
                    proc.stdin.close()
                except OSError:
                    pass
            deadline = started + timeout_sec
            next_hb = started + heartbeat_sec if heartbeat_sec > 0 else float("inf")
            cap_grace_deadline: float | None = None
            rate_limit_grace_deadline: float | None = None
            rc: int | None = None
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                now = time.monotonic()
                if rate_limit_event.is_set():
                    if rate_limit_grace_deadline is None:
                        rate_limit_grace_deadline = now + 3.0
                    elif now >= rate_limit_grace_deadline:
                        _kill_pg(proc)
                        t_out.join(timeout=2)
                        t_err.join(timeout=2)
                        hint = rate_limit_msg_box[-1] if rate_limit_msg_box else "429 Too Many Requests"
                        with write_lock:
                            had_prog = bool(activity_state["had_progress"])
                        raise ModelRateLimitError(
                            f"{argv[0]} 触发上游 429 频率/配额限流（{hint}），已立即止损避免重试雪崩。日志：`{live_log}`",
                            had_progress=had_prog,
                        )
                else:
                    rate_limit_grace_deadline = None
                if capacity_event.is_set():
                    if cap_grace_deadline is None:
                        # codex-cli 0.172.0 deadlocks on capacity errors without retrying; abort in 3s so outer cooldown+resume can recover quickly!
                        cap_grace_deadline = now + 3.0
                    elif now >= cap_grace_deadline:
                        _kill_pg(proc)
                        t_out.join(timeout=2)
                        t_err.join(timeout=2)
                        hint = capacity_msg_box[-1] if capacity_msg_box else "model at capacity"
                        with write_lock:
                            had_prog = bool(activity_state["had_progress"])
                        raise ModelCapacityError(
                            f"{argv[0]} 模型满载卡死（{hint}），已快速熔断。日志：`{live_log}`",
                            had_progress=had_prog,
                        )
                else:
                    cap_grace_deadline = None
                with write_lock:
                    idle_for = now - activity_state["last_at"]
                    last_label = str(activity_state["label"])
                if idle_timeout_sec > 0 and idle_for >= idle_timeout_sec:
                    _kill_pg(proc)
                    t_out.join(timeout=2)
                    t_err.join(timeout=2)
                    raise TimeoutError(
                        f"{argv[0]} 连续 {int(idle_for)}s 无任何新进展（判定卡死，最后动作：{last_label}），"
                        f"已强停止损。实时日志：`{live_log}`"
                    )
                if now >= deadline:
                    _kill_pg(proc)
                    t_out.join(timeout=2)
                    t_err.join(timeout=2)
                    raise TimeoutError(
                        f"{argv[0]} 仍在运行但达到总时长上限（{timeout_sec}s，最后动作：{last_label}）。"
                        f"已保留实时日志：`{live_log}`"
                    )
                if on_heartbeat is not None and now >= next_hb:
                    try:
                        on_heartbeat(int(now - started), last_label)
                    except Exception:
                        log.exception("on_heartbeat callback failed")
                    next_hb = now + heartbeat_sec
                time.sleep(0.5)
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            if self.registry.is_cancelled(task_id):
                raise CancelledError(f"Task {task_id} cancelled")
            if rc != 0 and rate_limit_event.is_set():
                hint = rate_limit_msg_box[-1] if rate_limit_msg_box else "429 Too Many Requests"
                with write_lock:
                    had_prog = bool(activity_state["had_progress"])
                raise ModelRateLimitError(
                    f"{argv[0]} 触发上游 429 频率/配额限流（{hint}），已立即止损避免重试雪崩。日志：`{live_log}`",
                    had_progress=had_prog,
                )
            return rc, "".join(stdout_chunks), "".join(stderr_chunks)
        finally:
            self.registry.unregister(task_id, proc)
            try:
                log_fp.close()
            except OSError:
                pass

    def _run_agy(
        self,
        *,
        task_id: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema_file: Path,
        cwd: Path,
        add_dirs: list[Path],
        read_only: bool,
        env: dict[str, str],
        live_log: Path,
        resume_session_id: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
    ) -> tuple[str, dict[str, Any], str | None]:
        resolved_model, effort_flag = _resolve_agy_model(role_cfg.model, role_cfg.effort)
        # agy CLI has no reliable read-only mode:
        # - `--mode plan` is a no-op with `--disable-slash-commands`, and still writes files
        #   under `--json-schema` even without `--disable-slash-commands`;
        # - omitting `--dangerously-skip-permissions` still allows built-in write tools / python3;
        # - `--sandbox` terminates the turn without structured output on blocked redirects.
        # Keep `--dangerously-skip-permissions` + `--disable-slash-commands` and enforce
        # read-only invariants at the orchestrator layer via ReadOnlyGuard in run_structured().
        argv = [
            "agy",
            "--model", resolved_model,
            "--output-format", "stream-json",
            "--json-schema", str(schema_file),
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        if effort_flag:
            argv.extend(["--effort", effort_flag])
        for d in add_dirs:
            if d.is_dir():
                argv.extend(["--add-dir", str(d)])
        argv.append(f"-p={prompt}")

        captured_sid: list[str] = [resume_session_id] if resume_session_id else []
        final_result_box: list[dict[str, Any]] = []

        def _on_agy_line(tag: str, line: str) -> str | None:
            if tag != "OUT":
                return None
            stripped = line.strip()
            if not stripped.startswith("{"):
                return None
            try:
                ev = json.loads(stripped)
            except json.JSONDecodeError:
                return None
            ev_type = ev.get("event")
            if ev_type == "init":
                cid = ev.get("conversation_id")
                if cid and (not captured_sid or captured_sid[0] != cid):
                    captured_sid[:] = [str(cid)]
                    if on_session_id is not None:
                        on_session_id(str(cid))
                return "会话已建立"
            if ev_type == "step_update":
                su = ev.get("step_update") or {}
                cid = su.get("conversation_id")
                if cid and not captured_sid:
                    captured_sid[:] = [str(cid)]
                    if on_session_id is not None:
                        on_session_id(str(cid))
                idx = su.get("step_index", "?")
                stype = su.get("step_type", "")
                tname = su.get("tool_name")
                state = su.get("state", "")
                return f"step {idx} · {tname or stype} ({state})"
            if ev_type == "result":
                res_obj = ev.get("result") or {}
                if isinstance(res_obj, dict):
                    final_result_box.append(res_obj)
                    cid = res_obj.get("conversation_id")
                    if cid and not captured_sid:
                        captured_sid[:] = [str(cid)]
                        if on_session_id is not None:
                            on_session_id(str(cid))
                return "输出最终结果"
            return None

        rc, stdout, stderr = self._exec(
            task_id=task_id,
            argv=argv,
            cwd=cwd,
            env=env,
            timeout_sec=role_cfg.timeout_sec,
            idle_timeout_sec=role_cfg.idle_timeout_sec,
            heartbeat_sec=role_cfg.heartbeat_sec,
            live_log=live_log,
            on_line=_on_agy_line,
            on_heartbeat=on_heartbeat,
        )
        combined = stdout + ("\n--- STDERR ---\n" + stderr if stderr else "")
        rate_limit_words = (
            "resource_exhausted",
            "quota",
            "429",
            "too many requests",
            "rate limit",
            "rate_limit",
            "usage limit",
            "usage_limit",
            "usagelimitexceeded",
            "hit your usage limit",
            "individual quota reached",
        )
        cap_err_words = (
            "capacity",
            "overloaded",
        )
        if rc != 0:
            err_tail = (stderr or stdout)[-800:]
            err_lower = err_tail.lower()
            if any(w in err_lower for w in rate_limit_words):
                raise ModelRateLimitError(f"agy 配额/限流耗尽（{role_cfg.model}）：{err_tail}")
            if any(w in err_lower for w in cap_err_words):
                raise ModelCapacityError(f"agy 容量不足（{role_cfg.model}）：{err_tail}")
            raise RuntimeError(f"agy 退出码 {rc}（日志 `{live_log}`）: {err_tail}")

        envelope: dict[str, Any] | None = final_result_box[-1] if final_result_box else None
        if envelope is None:
            for raw_line in reversed(stdout.splitlines()):
                s = raw_line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev, dict):
                    if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
                        envelope = ev["result"]
                        break
                    if "status" in ev or "structured_output" in ev or "response" in ev:
                        envelope = ev
                        break
        if envelope is None:
            envelope = _extract_json_object(stdout)
        if isinstance(envelope, dict) and envelope.get("event") == "result" and isinstance(envelope.get("result"), dict):
            envelope = envelope["result"]
        if envelope.get("status") == "ERROR":
            err_msg = str(envelope.get("error") or combined[-800:])
            err_lower = err_msg.lower()
            if any(w in err_lower for w in rate_limit_words):
                raise ModelRateLimitError(f"agy 配额/限流耗尽（{role_cfg.model}）：{err_msg}")
            if any(w in err_lower for w in cap_err_words):
                raise ModelCapacityError(f"agy 容量不足（{role_cfg.model}）：{err_msg}")
            raise RuntimeError(f"agy 返回错误: {err_msg}")
        if isinstance(envelope.get("structured_output"), dict):
            data = envelope["structured_output"]
        elif "response" in envelope and isinstance(envelope["response"], str):
            data = _extract_json_object(envelope["response"])
        elif "response" in envelope and isinstance(envelope["response"], dict):
            data = envelope["response"]
        else:
            data = envelope
        return combined, data, (captured_sid[0] if captured_sid else None)

    def _run_codex(
        self,
        *,
        task_id: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema_file: Path,
        out_file: Path,
        cwd: Path,
        read_only: bool,
        env: dict[str, str],
        live_log: Path,
        resume_session_id: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
        on_heartbeat: Callable[[int, str], None] | None = None,
        images: list[Path] | None = None,
        artifact_dir: Path | None = None,
    ) -> tuple[str, dict[str, Any], str | None]:
        prompt_arg = prompt
        if len(prompt.encode("utf-8")) > 200_000:
            prompt_file = out_file.with_name("prompt.md")
            prompt_file.write_text(prompt, encoding="utf-8")
            prompt_arg = f"Read the full instructions from `{prompt_file}` and follow them strictly."

        image_args: list[str] = []
        for img in images or []:
            if Path(img).is_file():
                image_args.extend(["-i", str(img)])

        sandbox_mode = "read-only" if read_only else "danger-full-access"
        config_args = ["-c", f'service_tier="{role_cfg.service_tier}"'] if role_cfg.service_tier else []
        if artifact_dir is not None:
            # Keep danger-full-access so live release acceptance can bind 127.0.0.1 and launch
            # headless Chrome on macOS while isolating temporary files into artifact_dir.
            config_args.extend([
                "-c", 'approval_policy="never"',
                "-c", f"shell_environment_policy.set.TMPDIR={json.dumps(str(artifact_dir))}",
            ])
        if resume_session_id:
            argv = [
                "codex", "exec", "resume",
                "--ignore-user-config",
                "--disable", "apps",
                *config_args,
                "-c", f'sandbox_mode="{sandbox_mode}"',
                "-m", role_cfg.model,
                "-c", f"model_reasoning_effort={role_cfg.effort}",
                "--output-schema", str(schema_file),
                "-o", str(out_file),
                *image_args,
                "--skip-git-repo-check",
                "--",
                resume_session_id,
                prompt_arg,
            ]
        else:
            argv = [
                "codex", "exec",
                "--ignore-user-config",
                "--disable", "apps",
                *config_args,
                "-m", role_cfg.model,
                "-c", f"model_reasoning_effort={role_cfg.effort}",
                "-s", sandbox_mode,
                "-C", str(cwd),
                "--output-schema", str(schema_file),
                "-o", str(out_file),
                *image_args,
                "--skip-git-repo-check",
                "--",
                prompt_arg,
            ]

        captured_sid: list[str] = [resume_session_id] if resume_session_id else []
        sid_re = re.compile(r"(?:session id:\s*|conversation\.id=)([0-9a-f-]{36})", re.IGNORECASE)

        def _on_codex_line(_tag: str, line: str) -> str | None:
            if not captured_sid:
                m_sid = sid_re.search(line)
                if m_sid:
                    sid = m_sid.group(1)
                    captured_sid.append(sid)
                    if on_session_id is not None:
                        try:
                            on_session_id(sid)
                        except Exception:
                            log.exception("on_session_id callback failed")
            if "tool_call_received" in line or "tool_name=" in line:
                m = re.search(r'tool_name="?([a-zA-Z0-9_.-]+)"?', line)
                if m:
                    return f"调用工具 {m.group(1)}"
            if "response.completed" in line and "error.message=" not in line:
                return "模型完成一轮响应"
            return None

        codex_env = dict(env, RUST_LOG="codex_otel=info")
        try:
            rc, stdout, stderr = self._exec(
                task_id=task_id,
                argv=argv,
                cwd=cwd,
                env=codex_env,
                timeout_sec=role_cfg.timeout_sec,
                idle_timeout_sec=role_cfg.idle_timeout_sec,
                heartbeat_sec=role_cfg.heartbeat_sec,
                live_log=live_log,
                stdin_text=None,
                on_line=_on_codex_line,
                on_heartbeat=on_heartbeat,
            )
        except (ModelCapacityError, ModelRateLimitError) as exc:
            if not exc.session_id and captured_sid:
                exc.session_id = captured_sid[0]
            raise

        combined = stdout + ("\n--- STDERR ---\n" + stderr if stderr else "")
        if rc != 0:
            raise RuntimeError(f"codex 退出码 {rc}（日志 `{live_log}`）: {(stderr or stdout)[-500:]}")
        if out_file.is_file() and out_file.read_text(encoding="utf-8").strip():
            data = _extract_json_object(out_file.read_text(encoding="utf-8"))
        else:
            data = _extract_json_object(stdout)
        return combined, data, (captured_sid[0] if captured_sid else None)

    def _run_claude(
        self,
        *,
        task_id: str,
        role_cfg: RoleConfig,
        prompt: str,
        schema_file: Path,
        cwd: Path,
        add_dirs: list[Path],
        read_only: bool,
        env: dict[str, str],
        live_log: Path,
        on_heartbeat: Callable[[int, str], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Pluggable Claude Code CLI backend (ready when `claude` CLI is installed)."""
        argv = [
            "claude",
            "-p", prompt,
            "--model", role_cfg.model,
            "--effort", role_cfg.effort,
            "--output-format", "json",
            "--json-schema", schema_file.read_text(encoding="utf-8"),
        ]
        if read_only:
            argv.extend(["--permission-mode", "plan"])
        else:
            argv.append("--dangerously-skip-permissions")
        for d in add_dirs:
            if d.is_dir():
                argv.extend(["--add-dir", str(d)])

        rc, stdout, stderr = self._exec(
            task_id=task_id,
            argv=argv,
            cwd=cwd,
            env=env,
            timeout_sec=role_cfg.timeout_sec,
            idle_timeout_sec=role_cfg.idle_timeout_sec,
            heartbeat_sec=role_cfg.heartbeat_sec,
            live_log=live_log,
            on_heartbeat=on_heartbeat,
        )
        combined = stdout + ("\n--- STDERR ---\n" + stderr if stderr else "")
        if rc != 0:
            raise RuntimeError(f"claude 退出码 {rc}（日志 `{live_log}`）: {(stderr or stdout)[-500:]}")
        envelope = _extract_json_object(stdout)
        if isinstance(envelope.get("structured_output"), dict):
            data = envelope["structured_output"]
        elif isinstance(envelope.get("result"), str):
            data = _extract_json_object(envelope["result"])
        else:
            data = envelope
        return combined, data

    def _save_transcript(
        self,
        task_id: str,
        stage: str,
        role_cfg: RoleConfig,
        raw: str,
        data: dict[str, Any],
    ) -> None:
        task_log_dir = self.cfg.logs_dir / task_id
        task_log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%H%M%S")
        (task_log_dir / f"{stamp}-{stage}-{role_cfg.cli}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (task_log_dir / f"{stamp}-{stage}-{role_cfg.cli}.log").write_text(
            raw,
            encoding="utf-8",
        )
