"""Deterministic 4-stage pipeline state machine with 6 hard-coded circuit breakers.

State graph (strictly unidirectional except bounded AUDITING -> DEVELOPING):
  PLANNING -> AWAITING_GO -> DEVELOPING -> AUDITING -> RELEASING -> DONE
                                 ^            |
                                 +-- (<=2) ---+
  Any stage -> NEEDS_USER (0 tokens until user replies) | CANCELLED | FAILED
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fnmatch
import json
import logging
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable
import uuid

from .config import AppConfig, ProjectConfig, RoleConfig, TierOverrideConfig, resolve_tier_policy
from .deploy import (
    ReleaseExecutionError,
    run_github_workflow_release,
    run_post_deploy_checks,
    run_post_merge_deploy,
    schedule_idle_reload,
)
from .feishu import IncomingMessage, Notifier
from .github_issues import format_issue_lifecycle_comment, post_issue_comment
from .release import (
    extract_release_instruction,
    format_recipes_for_prompt,
    format_release_plan_markdown,
    get_project_release_config,
    resolve_effective_release_plan,
    validate_release_plan,
)
from .web import task_web_url
from .git_ops import (
    DiffStats,
    MergeConflictError,
    MergeShaUnverifiedError,
    TestReport,
    commit_worktree_changes,
    create_worktree,
    ensure_clean_mirror,
    get_diff_between,
    get_diff_numstat,
    get_merge_conflict_diff,
    merge_pr_locked,
    push_and_upsert_pr,
    push_worktree_branch,
    rebase_worktree_onto_default,
    remove_worktree,
    reset_worktree_head,
    resolve_merge_base,
    run_project_tests,
    verify_release_checkout,
    verify_and_clean_worktree,
)
from .workflows import workflow_block_reason, workflow_execution_status
from .prompts import (
    AUDIT_SCHEMA,
    DEV_SCHEMA,
    PLAN_REVIEW_SCHEMA,
    PLAN_SCHEMA,
    RELEASE_DESIGN_SCHEMA,
    RELEASE_SCHEMA,
    TRIAGE_SCHEMA,
    build_audit_prompt,
    build_dev_prompt,
    build_plan_prompt,
    build_plan_review_prompt,
    build_plan_revision_prompt,
    build_release_design_prompt,
    build_release_prompt,
    build_triage_prompt,
)
from .project_admin import reload_config_into, save_project_release
from .release_design import (
    build_release_diff,
    compute_release_base_hash,
    format_release_draft_markdown,
    inspect_repo_release_context,
    merge_release_draft,
    resolve_release_designer_role,
    validate_release_draft,
)
from .readonly_guard import ReadOnlyViolation
from .runners import (
    CLIRunner,
    CancelledError,
    ModelCapacityError,
    ModelRateLimitError,
    PoolCooldownTracker,
    ProcessRegistry,
    _parse_iso_utc,
    detect_host_capabilities,
    format_host_capabilities,
    parse_pool_cooldown_reason,
)
from .store import (
    ACTIVE_STATES,
    REOPENABLE_TERMINAL_STATES,
    TERMINAL_STATES,
    TIER_SOURCE_LABELS,
    TRIVIAL_ACK_WORDS,
    ReleaseDraftSession,
    Task,
    TaskStateConflictError,
    TaskStore,
    _utc_now,
    allowed_resume_stages_for_task,
    extract_tier_source,
    tier_source_label,
)
from .memory import MemoryStore

log = logging.getLogger("devflow.pipeline")

_APPROVE_WORDS = frozenset({"go", "ok", "yes", "y", "确认", "批准", "同意", "开工", "开始", "干", "approve", "lgtm"})
_CANCEL_WORDS = frozenset({"stop", "cancel", "abort", "取消", "停止", "终止", "算了"})
_RELEASE_WORDS = frozenset({"release", "发布", "确认发布", "执行发布", "重试发布"})
_SKIP_RELEASE_WORDS = frozenset({"skip_release", "skip-release", "跳过发布", "不发了", "这次不发了", "只合并"})
_RETRY_WORDS = frozenset({"retry", "重试", "resume", "继续"})
_CONTROL_WORDS = _APPROVE_WORDS | _RELEASE_WORDS | _SKIP_RELEASE_WORDS | _RETRY_WORDS
_APPLY_RELEASE_DRAFT_WORDS = frozenset({"应用", "apply", "保存", "确认应用", "确认保存"})
_CANCEL_RELEASE_DRAFT_WORDS = frozenset({"stop", "cancel", "abort", "取消", "停止", "终止", "算了", "放弃"})
_RELEASE_DESIGN_LINE_RE = re.compile(r"^\s*发布方案\s*[:：]\s*(\S+)(.*)$")
_STATUS_WORDS = frozenset({"status", "状态", "进度", "list"})
_HELP_WORDS = frozenset({"help", "帮助", "?"})
_TRIVIAL_ACK_WORDS = TRIVIAL_ACK_WORDS
REOPEN_CONTROL_WORDS = _CONTROL_WORDS | _CANCEL_WORDS | _STATUS_WORDS | _HELP_WORDS


@dataclass
class ControlActionResult:
    ok: bool
    http_status: int
    message: str
    current_status: str
    background: Callable[[], Any] | None = None


_WARM_DEV_SESSION_TTL_SEC = 600
_CONFLICT_REVIEW_SOURCES = frozenset({"merge_conflict", "rebase_conflict"})
_MERGE_TEST_FAILED_SOURCES = frozenset({"merge_test_failed", "rebase_test_failed"})
_STRUCTURED_NON_CONFLICT_REVIEW_SOURCES = frozenset(
    {"merge_test_failed", "rebase_test_failed", "test_failed", "release_acceptance"}
)


_CODE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}(?![A-Za-z0-9_])"
)
_BACKTICK_CODE_RE = re.compile(r"`[^`]*`")
_EMPTY_PARENS_RE = re.compile(r"(?:\(\s*\)|（\s*）)")


def _clean_plain_brief_fragment(text: str) -> str:
    cleaned = _BACKTICK_CODE_RE.sub("", str(text or ""))
    cleaned = _CODE_PATH_RE.sub("", cleaned)
    cleaned = _EMPTY_PARENS_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^[，,、；;：:\-—\s]+|[，,、；;：:\-—\s]+$", "", cleaned).strip()
    return cleaned


def _ensure_plan_user_brief(plan: dict[str, Any]) -> dict[str, Any]:
    """Ensure ok plans always carry a non-empty plain-language user_brief without overwriting valid model output."""
    if not isinstance(plan, dict):
        return plan
    out = dict(plan)
    if str(out.get("status") or "").strip().lower() != "ok":
        return out
    existing = str(out.get("user_brief") or "").strip()
    if existing:
        return out
    title = _clean_plain_brief_fragment(str(out.get("title") or ""))
    summary = _clean_plain_brief_fragment(str(out.get("summary") or ""))
    if title and summary:
        fallback = summary if title in summary else f"{title}：{summary}"
    else:
        fallback = summary or title
    if not fallback:
        fallback = "本次改动将按既定方案完成功能优化，并确保现有能力正常运行。"
    out["user_brief"] = fallback
    return out


def _build_merge_conflict_note(
    default_branch: str,
    detail: str,
    *,
    label: str = "冲突详情",
    merge_method: str = "squash",
) -> str:
    use_rebase = str(merge_method or "squash").strip().lower() == "rebase"
    sync_cmd = (
        f"`git rebase origin/{default_branch}`"
        if use_rebase
        else f"`git merge --no-edit origin/{default_branch}`"
    )
    return (
        f"合并队列检测到与最新 `origin/{default_branch}` 存在代码冲突（本地 `origin/{default_branch}` 引用已同步至最新）。"
        f"请直接在当前工作区执行 {sync_cmd} 解决所有冲突，"
        f"完整保留主干已有新功能和本任务改动，提交解决结果并跑通全部测试命令。\n\n{label}：\n{detail}"
    )


def _extract_conflict_note_from_review(review: dict[str, Any] | None) -> str:
    """Return persisted merge/rebase conflict note if review represents a pending conflict."""
    if not isinstance(review, dict):
        return ""
    if str(review.get("source") or "").strip() not in _CONFLICT_REVIEW_SOURCES:
        return ""
    if str(review.get("status") or "").strip() == "approved":
        return ""
    note = str(review.get("merge_conflict_note") or "").strip()
    if note:
        return note
    issues = review.get("blocking_issues")
    if isinstance(issues, list):
        for item in issues:
            text = str(item or "").strip()
            if text:
                return text
    return str(review.get("summary") or "").strip()


def _extract_test_output_from_review(review: dict[str, Any] | None) -> str:
    """Return persisted orchestrator failed test output from review payload if present."""
    if not isinstance(review, dict):
        return ""
    if str(review.get("status") or "").strip() == "approved":
        return ""
    return str(review.get("test_output") or "").strip()


def _is_pending_rebase_conflict(task: Task) -> bool:
    """Determine whether a task has an unresolved merge/rebase conflict awaiting dev resolution."""
    review = task.last_review
    if isinstance(review, dict):
        source = str(review.get("source") or "").strip()
        if source in _CONFLICT_REVIEW_SOURCES and str(review.get("status") or "").strip() != "approved":
            return True
        if source in _STRUCTURED_NON_CONFLICT_REVIEW_SOURCES:
            return False
    last_q = (task.last_question or "").lower()
    return ("rebase" in last_q or "合并冲突" in last_q) and "测试未通过" not in last_q


def _build_test_failed_review(
    existing_review: dict[str, Any] | None,
    summary: str,
    output: str,
    *,
    source: str = "test_failed",
    preserve_existing_blocking: bool = True,
) -> dict[str, Any]:
    """Persist failed independent test output into last_review_json without losing active review/conflict blockers."""
    truncated_output = (output or summary or "")[-4000:]
    if (
        preserve_existing_blocking
        and isinstance(existing_review, dict)
        and str(existing_review.get("status") or "").strip() != "approved"
        and str(existing_review.get("source") or "").strip() not in {"test_failed", *_MERGE_TEST_FAILED_SOURCES}
        and (
            existing_review.get("blocking_issues")
            or str(existing_review.get("source") or "").strip() in {*_CONFLICT_REVIEW_SOURCES, "release_acceptance"}
        )
    ):
        updated = dict(existing_review)
        updated["status"] = "changes_requested"
        updated["test_output"] = truncated_output
        return updated
    return {
        "status": "changes_requested",
        "source": source,
        "summary": f"编排器独立测试未通过：{summary}",
        "blocking_issues": [f"编排器独立测试未通过：{summary}"],
        "non_blocking_notes": [],
        "question": "",
        "test_output": truncated_output,
    }


def _clear_stale_test_review_fields(existing_review: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Clear stale test-failure review state or test_output field once tests pass."""
    if not isinstance(existing_review, dict):
        return False, None
    source = str(existing_review.get("source") or "").strip()
    if source in {"test_failed", *_MERGE_TEST_FAILED_SOURCES}:
        return True, None
    if "test_output" in existing_review:
        cleaned = dict(existing_review)
        cleaned.pop("test_output", None)
        return True, json.dumps(cleaned, ensure_ascii=False)
    return False, None


def _eligible_warm_dev_session(task: Task, dev_role: RoleConfig, ttl_sec: int = _WARM_DEV_SESSION_TTL_SEC) -> str | None:
    """Reuse Codex dev session across pauses/rework ONLY if same model and <= 10 min warm cache."""
    if dev_role.cli != "codex" or not task.dev_session_id or not task.dev_session_at:
        return None
    if task.dev_session_model != dev_role.model:
        return None
    try:
        saved = datetime.strptime(task.dev_session_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    age = (datetime.now(timezone.utc) - saved).total_seconds()
    return task.dev_session_id if 0 <= age <= ttl_sec else None


_TIER_RANK: dict[str, int] = {"S": 0, "M": 1, "L": 2}
_RANK_TO_TIER: dict[int, str] = {0: "S", 1: "M", 2: "L"}
_DEFAULT_TIER_REASON = "未开启 pipeline.triage，按 M 执行"
_HIGH_RISK_KEYWORDS_RE = re.compile(
    r"认证|鉴权|权限|token|密钥|secret|迁移|migration|删除|delete|部署|deploy|数据库|schema|安全|security",
    re.IGNORECASE,
)
_TIER_TAG_RE = re.compile(r"(^|[\s。，！!?,;；])#([SML])(?=[\s。，！!?,;；]|$)", re.IGNORECASE)
_TIER_CMD_RE = re.compile(
    r"^\s*(?:升级|升档|降级|降档|tier)\s*[:：]?\s*#?([SML])(?=\s|$|[。，！!?,;；])",
    re.IGNORECASE,
)


def extract_preset(text: str) -> tuple[str | None, str]:
    preset: str | None = None
    for tag in ("heavy", "fast"):
        pattern = re.compile(rf"(?:^|[\s。，！!?,;；])#{tag}(?=[\s。，！!?,;；]|$)", re.IGNORECASE)
        if pattern.search(text):
            preset = tag
            text = re.sub(rf"#{tag}(?=[\s。，！!?,;；]|$)", " ", text, flags=re.IGNORECASE)
    return preset, re.sub(r"\s+", " ", text).strip()


def extract_tier(text: str) -> tuple[str | None, str]:
    tier: str | None = None
    for match in _TIER_TAG_RE.finditer(text):
        tier = match.group(2).upper()
    if tier is not None:
        text = _TIER_TAG_RE.sub(r"\1 ", text)
    return tier, re.sub(r"\s+", " ", text).strip()


def extract_tier_command(text: str) -> tuple[str | None, str]:
    """Parse manual tier change commands (`升级 L` / `升级 M` / `tier L` / `#S/#M/#L`)."""
    raw = text.strip()
    m = _TIER_CMD_RE.match(raw)
    if m:
        target = m.group(1).upper()
        rest = raw[m.end():].strip(" \t\r\n，。,;；:：")
        return target, rest
    tag_tier, cleaned = extract_tier(raw)
    if tag_tier is not None:
        return tag_tier, cleaned
    return None, raw


def match_high_risk_keywords(text: str) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for match in _HIGH_RISK_KEYWORDS_RE.finditer(text or ""):
        token = match.group(0)
        key = token.lower()
        if key not in seen:
            seen.add(key)
            hits.append(token)
    return hits


def match_sensitive_paths(files: tuple[str, ...] | list[str], patterns: tuple[str, ...] | list[str]) -> list[str]:
    clean_patterns = [str(p).strip().lstrip("./") for p in patterns if str(p).strip()]
    if not clean_patterns:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for raw_path in files:
        norm = str(raw_path).strip().lstrip("./")
        if not norm or norm in seen:
            continue
        for pat in clean_patterns:
            if fnmatch.fnmatch(norm, pat) or (pat.startswith("**/") and fnmatch.fnmatch(norm, pat[3:])):
                seen.add(norm)
                matched.append(norm)
                break
    return matched


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX-style path glob (supporting `**`, `*`, `?`) into a regex."""
    pat = str(pattern).strip().replace("\\", "/").lstrip("./")
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        if pat[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _partition_diff_stats(
    stats: DiffStats,
    test_path_globs: tuple[str, ...] | list[str],
) -> tuple[int, int, int]:
    """Split DiffStats into (prod_file_count, prod_total_lines, test_total_lines)."""
    compiled = [_glob_to_regex(p) for p in test_path_globs if str(p).strip()]

    def _is_test(raw_path: str) -> bool:
        if not compiled:
            return False
        norm = str(raw_path).strip().replace("\\", "/").lstrip("./")
        if not norm:
            return False
        return any(rx.match(norm) for rx in compiled)

    if stats.file_stats:
        prod_files = 0
        prod_lines = 0
        test_lines = 0
        for path, added, deleted in stats.file_stats:
            lines = added + deleted
            if _is_test(path):
                test_lines += lines
            else:
                prod_files += 1
                prod_lines += lines
        return prod_files, prod_lines, test_lines

    if not stats.files:
        return stats.file_count, stats.total_lines, 0
    prod_file_list = [f for f in stats.files if not _is_test(f)]
    if not prod_file_list:
        return 0, 0, stats.total_lines
    return len(prod_file_list), stats.total_lines, 0


def _is_auto_escalated_L(task: Task) -> bool:
    """Return True when the task's current L tier was reached via auto_escalation."""
    if task.effective_tier != "L":
        return False
    for entry in reversed(task.tier_history_list):
        if isinstance(entry, dict) and str(entry.get("to") or "").strip().upper() == "L":
            return str(entry.get("source") or "").strip() == "auto_escalation"
    return False


def _count_review_responses(responses: list[str]) -> tuple[int, int]:
    """Count adopted vs rejected items from supervisor's review_responses list."""
    adopted = 0
    rejected = 0
    for item in responses:
        text = str(item or "").strip()
        if not text:
            continue
        if re.search(r"不采纳|未采纳|不接受|未接受|拒绝|维持原|暂不|忽略", text):
            rejected += 1
        elif re.search(r"采纳|接受|已补充|已修改|已修订|已调整|已采", text):
            adopted += 1
        else:
            adopted += 1
    return adopted, rejected


def _result_meta(res: Any) -> dict[str, Any]:
    """Build event `_meta` dictionary from a RunResult (never stored into plan_json/last_review_json)."""
    meta: dict[str, Any] = {
        "cli": res.cli,
        "model": res.model,
        "effort": res.effort,
        "duration_sec": res.duration_sec,
    }
    usage = getattr(res, "usage", None)
    if usage is not None and getattr(usage, "total_tokens", 0) > 0:
        if hasattr(usage, "to_dict"):
            meta["tokens"] = usage.to_dict()
        elif isinstance(usage, dict):
            meta["tokens"] = dict(usage)
    return meta


class Orchestrator:
    def __init__(
        self,
        cfg: AppConfig,
        store: TaskStore,
        notifier: Notifier,
        runner: CLIRunner | None = None,
        registry: ProcessRegistry | None = None,
        issue_commenter: Callable[[AppConfig, ProjectConfig, int, str], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.registry = registry or ProcessRegistry()
        self._issue_commenter = issue_commenter or post_issue_comment
        self._issue_comment_lock = threading.Lock()
        self._issue_comment_sent: set[str] = set()
        if runner is None:
            self.cooldowns = PoolCooldownTracker(store=self.store)
            self.runner = CLIRunner(
                cfg,
                self.registry,
                usage_recorder=self._record_token_usage,
                cooldowns=self.cooldowns,
            )
        else:
            self.runner = runner
            if hasattr(self.runner, "usage_recorder") and getattr(self.runner, "usage_recorder", None) is None:
                self.runner.usage_recorder = self._record_token_usage
            existing_cd = getattr(self.runner, "cooldowns", None)
            if isinstance(existing_cd, PoolCooldownTracker):
                existing_cd.attach_store(self.store)
                self.cooldowns = existing_cd
            else:
                self.cooldowns = PoolCooldownTracker(store=self.store)
                if isinstance(self.runner, CLIRunner):
                    self.runner.cooldowns = self.cooldowns
        self.memory = MemoryStore(cfg.memory_dir, cfg.repos_dir)
        # Per-project merge queue lock (serializes RELEASING rebase + acceptance + PR merge)
        self._project_locks: dict[str, threading.Lock] = {
            pid: threading.Lock() for pid in cfg.projects
        }
        # Separate per-project post-merge release lock so long workflow polls never block PR merges
        self._release_locks: dict[str, threading.Lock] = {
            pid: threading.Lock() for pid in cfg.projects
        }
        # Short-lived per-project mirror lock (protects repos/<pid> git fetch/worktree add/remove)
        self._mirror_locks: dict[str, threading.Lock] = {
            pid: threading.Lock() for pid in cfg.projects
        }
        self._task_locks_guard = threading.Lock()
        self._task_locks: dict[str, threading.Lock] = {}
        self._dev_queue_threads_guard = threading.Lock()
        self._dev_queue_threads: set[threading.Thread] = set()

    def _record_token_usage(
        self,
        *,
        task_id: str,
        stage: str,
        step_label: str,
        cli: str,
        model: str,
        effort: str | None,
        usage: Any,
        duration_sec: float,
        status: str,
        log_file: str,
        source: str = "live",
    ) -> None:
        """Persist token usage reported by CLIRunner with automatic task/schedule project attribution."""
        if usage is None or getattr(usage, "total_tokens", 0) <= 0:
            return
        project_id: str | None = None
        task = self.store.get_task(task_id)
        if task is not None:
            project_id = task.project_id
        elif str(task_id).startswith("schedule-"):
            sched = self.store.get_schedule(str(task_id).removeprefix("schedule-"))
            if sched:
                project_id = sched.get("project_id")
        elif str(task_id).startswith("reldesign--"):
            parts = str(task_id).split("--")
            if len(parts) >= 2 and parts[1]:
                project_id = parts[1]
        self.store.record_token_usage(
            task_id=task_id,
            project_id=project_id,
            stage=stage,
            step_label=step_label,
            cli=cli,
            model=model,
            effort=effort,
            input_tokens=usage.input_tokens,
            uncached_input_tokens=usage.uncached_input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            total_tokens=usage.total_tokens,
            non_cached_tokens=usage.non_cached_tokens,
            duration_sec=duration_sec,
            status=status,
            log_file=log_file,
            source=source,
            upsert=True,
        )

    def list_pool_cooldowns(self) -> list[dict[str, Any]]:
        return self.cooldowns.list_active()

    def clear_pool_cooldown(self, pool_key: str) -> bool:
        return self.cooldowns.clear_pool(pool_key)

    def clear_all_pool_cooldowns(self) -> int:
        return self.cooldowns.clear_all()

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._task_locks.setdefault(task_id, threading.Lock())

    def _merge_lock(self, project_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._project_locks.setdefault(project_id, threading.Lock())

    def _release_lock(self, project_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._release_locks.setdefault(project_id, threading.Lock())

    def _mirror_lock(self, project_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._mirror_locks.setdefault(project_id, threading.Lock())

    def _project_dev_concurrency(self, project_id: str | None) -> int:
        if not project_id:
            return 0
        proj = self.cfg.projects.get(project_id)
        if proj is None:
            return 0
        return max(0, int(getattr(proj, "max_dev_concurrency", 0) or 0))

    def _notify_task_dev_queued(self, task: Task, trigger_id: str = "") -> None:
        limit = self._project_dev_concurrency(task.project_id)
        occupied = self.store.count_project_dev_slots(task.project_id) if task.project_id else 0
        ahead = self.store.get_dev_queue_ahead_count(task.id)
        limit_str = f"占用 {occupied}/{limit}" if limit > 0 else f"当前在途 {occupied}"
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=(
                f"⏳ `{task.id}` 方案已确认，项目 `{task.project_id}` 开发并发已满"
                f"（{limit_str}，前方 {ahead} 个排队任务），已进入开发排队队列。"
                "前序任务合入主干或取消释放槽位后，将自动基于最新主干拉起开工。"
            ),
            dedup_key=f"dev-queued-{trigger_id or task.id}-{task.updated_at}",
            fallback_url=task_web_url(self.cfg, task.id, "plan"),
        )
        self.notify_issue_lifecycle(
            task,
            "dev_queued",
            detail=f"项目开发并发已满（{limit_str}，前方 {ahead} 个排队任务），前序任务合入主干或取消后将自动拉起开发。",
            dedup_key=f"dev_queued-{task.id}-{task.updated_at}",
        )

    def drain_dev_queue(self, project_id: str | None = None) -> list[str]:
        """Claim and asynchronously launch FIFO dev-queued tasks whenever project dev slots are free."""
        target_pids = [project_id] if project_id else list(self.cfg.projects.keys())
        launched: list[str] = []
        for pid in target_pids:
            if not pid or pid not in self.cfg.projects:
                continue
            limit = self._project_dev_concurrency(pid)
            while True:
                claimed = self.store.claim_next_queued_dev_task(pid, limit)
                if claimed is None:
                    break
                if self.registry.is_cancelled(claimed.id):
                    self.store.cancel_task_if_active(claimed.id, reason="cancelled")
                    continue
                launched.append(claimed.id)
                worker = threading.Thread(
                    target=self._run_dequeued_dev_task,
                    args=(claimed.id,),
                    name=f"devflow-devq-{claimed.id}",
                    daemon=True,
                )
                with self._dev_queue_threads_guard:
                    self._dev_queue_threads.add(worker)
                worker.start()
        return launched

    def _run_dequeued_dev_task(self, task_id: str) -> None:
        cur_thread = threading.current_thread()
        try:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATES or self.registry.is_cancelled(task_id):
                return
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=(
                    f"🚀 `{task.id}` 已获取项目 `{task.project_id}` 开发并发槽位，"
                    "开始基于最新主干自动执行：开发 → 审核 → 合并发布。"
                ),
                dedup_key=f"dev-queue-start-{task.id}-{task.updated_at}",
                fallback_url=task_web_url(self.cfg, task.id, "logs"),
                verbose_only=True,
            )
            self.run_delivery_stages(task_id)
        except Exception as exc:
            log.exception("Dequeued dev task %s failed", task_id)
            try:
                self.fail_task(task_id, f"开发队列任务执行异常：{exc}")
            except Exception:
                log.exception("Failed to transition dequeued task %s to FAILED", task_id)
        finally:
            with self._dev_queue_threads_guard:
                self._dev_queue_threads.discard(cur_thread)

    def recover_queued_dev_tasks(self) -> list[str]:
        """Idempotently drain persisted dev-queued tasks on startup (respecting paused in-flight slot holders)."""
        return self.drain_dev_queue(None)

    def wait_for_dev_queue(self, timeout: float = 10.0) -> bool:
        """Wait for all currently launched (and chained) background dev-queue worker threads to finish."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        cur = threading.current_thread()
        while True:
            with self._dev_queue_threads_guard:
                threads = [t for t in self._dev_queue_threads if t is not cur]
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for t in threads:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                t.join(timeout=rem)

    def _post_notification(self, *, verbose_only: bool = False, **kwargs: Any) -> None:
        if verbose_only and getattr(self.cfg.feishu, "notify_mode", "concise") != "verbose":
            return
        try:
            self.notifier.post(**kwargs)
        except TypeError as exc:
            if "fallback_url" not in kwargs or "fallback_url" not in str(exc):
                raise
            kwargs.pop("fallback_url", None)
            self.notifier.post(**kwargs)

    def _extract_attachment_paths(self, task: Task) -> list[Path]:
        """Extract existing local image attachment paths safely confined under cfg.attachments_dir."""
        root = self.cfg.attachments_dir.resolve()
        texts = [task.request_text or "", *(n.get("text", "") for n in task.user_notes)]
        found: list[Path] = []
        seen: set[Path] = set()
        for text in texts:
            for raw in re.findall(r"\[图片:\s*([^\]]+)\]", text):
                try:
                    p = Path(raw.strip()).resolve()
                    p.relative_to(root)
                except (OSError, ValueError):
                    continue
                if p.is_file() and p not in seen:
                    seen.add(p)
                    found.append(p)
        return found

    def _next_dev_round(self, task: Task, *, persist: bool = True) -> int:
        hist_rounds = sum(
            1 for event in self.store.list_events(task.id, limit=10000)
            if event.get("kind") in {"dev_done", "test_failed"}
        )
        next_round = max(task.dev_round, hist_rounds) + 1
        if persist:
            self.store.update_task(task.id, dev_round=next_round)
        return next_round

    def _collect_previous_reviews(self, task_id: str) -> list[dict[str, Any]]:
        """Load audit and release acceptance verdicts from SQLite since the latest reopen event."""
        reviews: list[dict[str, Any]] = []
        for event in self.store.list_events(task_id, limit=1000):
            stage = event.get("stage")
            kind = event.get("kind")
            if kind == "reopened":
                reviews.clear()
                continue
            is_audit = stage == "AUDITING" and kind in {"changes_requested", "approved", "needs_user", "blocked"}
            is_release_reject = stage == "RELEASING" and kind == "changes_requested"
            if not (is_audit or is_release_reject):
                continue
            try:
                payload = json.loads(event.get("payload_json") or "")
                if not isinstance(payload, dict):
                    raise ValueError("event payload is not an object")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {
                    "status": event.get("kind", ""),
                    "summary": event.get("summary", ""),
                    "blocking_issues": [],
                }
            reviews.append(payload)
        return reviews

    def _record_test_run(
        self,
        task_id: str,
        project: ProjectConfig,
        report: TestReport,
        *,
        round_num: int,
        stage: str,
    ) -> dict[str, Any]:
        """Persist sanitized structured evidence for an independent orchestrator test run."""
        from .export_static import sanitize_text

        raw_cmds = getattr(report, "commands", None)
        commands_list: list[dict[str, Any]] = []
        if isinstance(raw_cmds, list) and raw_cmds:
            for item in raw_cmds:
                if not isinstance(item, dict):
                    continue
                cmd_entry: dict[str, Any] = {
                    "command": sanitize_text(str(item.get("command") or "")),
                    "exit_code": item.get("exit_code"),
                    "passed": bool(item.get("passed", False)),
                }
                if item.get("error"):
                    cmd_entry["error"] = sanitize_text(str(item["error"]))[:400]
                commands_list.append(cmd_entry)
        elif project.test_commands:
            fallback_rc = getattr(report, "exit_code", None)
            if fallback_rc is None:
                fallback_rc = 0 if report.passed else 1
            for cmd in project.test_commands:
                commands_list.append({
                    "command": sanitize_text(" ".join(str(x) for x in cmd)),
                    "exit_code": fallback_rc,
                    "passed": bool(report.passed),
                })

        exit_code = getattr(report, "exit_code", None)
        if exit_code is None:
            if commands_list:
                exit_code = commands_list[-1].get("exit_code")
            else:
                exit_code = 0 if report.passed else 1

        raw_tail = (report.output or report.summary or "") if not report.passed else ""
        output_tail = sanitize_text(raw_tail)[-3000:] if raw_tail else ""
        entry: dict[str, Any] = {
            "round": int(round_num),
            "stage": str(stage),
            "passed": bool(report.passed),
            "exit_code": exit_code,
            "summary": sanitize_text(str(report.summary or ""))[:600],
            "commands": commands_list,
            "output_tail": output_tail,
            "at": _utc_now(),
        }
        cur_task = self.store.get_task(task_id)
        existing_runs = list(cur_task.test_runs) if cur_task is not None else []
        existing_runs.append(entry)
        if len(existing_runs) > 20:
            existing_runs = existing_runs[-20:]
        self.store.update_task(
            task_id,
            test_runs_json=json.dumps(existing_runs, ensure_ascii=False),
        )
        return entry

    # ------------------------------------------------------------------
    # Feishu / CLI message entrypoint
    # ------------------------------------------------------------------
    def handle_incoming(self, msg: IncomingMessage) -> None:
        if not self.store.mark_message_seen(msg.message_id):
            log.info("Skipping duplicate message %s", msg.message_id)
            return

        # 1. Check if this is a reply inside an existing task thread
        existing = self.store.find_by_thread_or_root(
            thread_id=msg.thread_id,
            root_id=msg.root_id,
            parent_id=msg.parent_id,
        )
        if existing is not None:
            if msg.thread_id and not existing.thread_id:
                existing = self.store.update_task(existing.id, thread_id=msg.thread_id)
            self._handle_thread_reply(existing, msg)
            return

        # 1.5 Check if this is a reply inside an existing release-design draft thread
        # Must run BEFORE require_mention check so owner replies ("应用" / clarifications) need no @mention.
        draft_session = self.store.find_release_draft_by_thread_or_root(
            thread_id=msg.thread_id,
            root_id=msg.root_id,
            parent_id=msg.parent_id,
        )
        if draft_session is not None:
            if msg.thread_id and not draft_session.thread_id:
                draft_session = self.store.update_release_draft_session(
                    draft_session.root_message_id,
                    thread_id=msg.thread_id,
                )
            self._handle_release_draft_reply(draft_session, msg)
            return

        # 2. Top-level message in group: require @mention when configured
        if self.cfg.feishu.require_mention and not msg.mentioned_bot:
            return

        # 2.5 Top-level release-design command (`发布方案：<project> <description>`).
        # Must run BEFORE extract_release_instruction & regular task creation, and ONLY matches when
        # the first non-empty line starts with `发布方案：` followed immediately by a unique project ID/alias.
        design_cmd = self._parse_release_design_command(msg.text)
        if design_cmd is not None:
            if self.cfg.feishu.owner_open_id and msg.sender_open_id != self.cfg.feishu.owner_open_id:
                log.info(
                    "Ignoring release-design command from non-owner sender %s",
                    msg.sender_open_id,
                )
                return
            design_pid, design_text = design_cmd
            self._handle_release_design_command(design_pid, design_text, msg)
            return

        lower = msg.text.strip().lower()
        if lower in _STATUS_WORDS:
            self._reply_status(msg.message_id)
            return
        if lower in _HELP_WORDS:
            self._reply_help(msg.message_id)
            return

        # Extract release instruction from raw multi-line text BEFORE extract_preset compresses whitespace
        release_text = extract_release_instruction(msg.text) or None
        preset, clean_text = extract_preset(msg.text)
        manual_tier, clean_text = extract_tier(clean_text)
        if not clean_text:
            return

        if msg.project_locked and msg.project_id and msg.project_id in self.cfg.projects:
            project_hint: str | None = msg.project_id
            is_locked = True
        else:
            project_hint = self.cfg.match_project_hint(clean_text)
            is_locked = False
        task = self.store.create_task(
            chat_id=msg.chat_id,
            root_message_id=msg.message_id,
            thread_id=msg.thread_id,
            project_id=project_hint,
            request_text=clean_text,
            preset=preset,
            release_text=release_text,
            project_locked=is_locked,
        )
        self.store.log_event(task.id, "PLANNING", "created", f"收到需求: {clean_text[:120]}")
        tier_tag_label = f" [档位: #{manual_tier}]" if manual_tier else (f" [档位: #{preset}]" if preset else "")
        proj_ack = (
            f"（已锁定项目：`{project_hint}`）"
            if is_locked
            else (f"（候选项目：`{project_hint}`）" if project_hint else "")
        )
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=(
                f"收到任务 `{task.id}`"
                + proj_ack
                + tier_tag_label
                + "，总指挥正在读取项目架构并生成方案（Plan）..."
            ),
            dedup_key=f"ack-{task.id}",
        )
        self.run_plan_stage(task.id, manual_tier=manual_tier)

    # ------------------------------------------------------------------
    # Release recipe natural-language drafting (Web & Feishu)
    # ------------------------------------------------------------------
    def _match_unique_project_token(self, token: str) -> str | None:
        cleaned = str(token or "").strip().rstrip(":：,，。.!！")
        if not cleaned:
            return None
        low = cleaned.lower()
        for pid in self.cfg.projects:
            if pid.lower() == low:
                return pid
        matched: list[str] = []
        for pid, proj in self.cfg.projects.items():
            names = [*(proj.aliases or ()), proj.label]
            if any(str(n or "").strip().lower() == low for n in names if str(n or "").strip()):
                matched.append(pid)
        if len(matched) == 1:
            return matched[0]
        return None

    def _parse_release_design_command(self, raw_text: str) -> tuple[str, str] | None:
        lines = str(raw_text or "").splitlines()
        first_idx: int | None = None
        for idx, line in enumerate(lines):
            if line.strip():
                first_idx = idx
                break
        if first_idx is None:
            return None
        m = _RELEASE_DESIGN_LINE_RE.match(lines[first_idx])
        if not m:
            return None
        project_id = self._match_unique_project_token(m.group(1))
        if not project_id:
            return None
        rest_first = m.group(2).strip()
        rest_lines = "\n".join(lines[first_idx + 1 :]).strip()
        design_text = "\n".join(part for part in (rest_first, rest_lines) if part).strip()
        return project_id, design_text

    def draft_project_release(
        self,
        project_id: str,
        text: str,
        *,
        previous_draft: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Draft an incremental project release config in read-only mode with deterministic validation."""
        project = self.cfg.projects.get(project_id)
        if project is None:
            raise KeyError(f"unknown project: {project_id}")
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("发布方案自然语言描述不能为空")

        existing_release = copy.deepcopy(project.release)
        base_hash = compute_release_base_hash(existing_release)
        extra_findings: list[dict[str, Any]] = []

        mirror_dir = self.cfg.repos_dir / project.id
        try:
            with self._mirror_lock(project.id):
                mirror_dir = ensure_clean_mirror(self.cfg, project)
        except Exception as exc:
            log.warning("ensure_clean_mirror failed during release design for %s: %s", project.id, exc)
            extra_findings.append({
                "severity": "info",
                "code": "mirror_refresh_failed",
                "recipe": "",
                "message": f"镜像刷新失败，已降级读取本地已有镜像（workflow 信息可能不是远端最新）：{str(exc)[:180]}",
            })

        repo_context = inspect_repo_release_context(mirror_dir)
        role_cfg = resolve_release_designer_role(self.cfg)
        prompt = build_release_design_prompt(
            project=project,
            request_text=clean_text,
            existing_release=existing_release,
            repo_context=repo_context,
            previous_draft=previous_draft,
            custom_system_prompt=role_cfg.system_prompt,
        )
        run_cwd = mirror_dir if mirror_dir.is_dir() else self.cfg.data_dir
        task_id = f"reldesign--{project.id}--{uuid.uuid4().hex[:8]}"

        try:
            res = self.runner.run_structured(
                task_id=task_id,
                stage="release_design",
                role_cfg=role_cfg,
                prompt=prompt,
                schema=RELEASE_DESIGN_SCHEMA,
                cwd=run_cwd,
                read_only=True,
            )
        except (ValueError, json.JSONDecodeError) as exc:
            log.warning("Release design returned non-JSON for %s: %s", project.id, exc)
            extra_findings.append({
                "severity": "warning",
                "code": "invalid_model_output",
                "recipe": "",
                "message": f"模型输出未能解析为合法 JSON：{str(exc)[:200]}",
            })
            return {
                "project_id": project.id,
                "draft": None,
                "diff": None,
                "findings": extra_findings,
                "questions": ["模型未返回合法 JSON 草案，请补充更明确的发布方案说明（驱动类型、workflow/命令/参数等）后重新生成。"],
                "base_hash": base_hash,
            }

        ro_viol = getattr(res, "readonly_violation", None)
        if ro_viol is not None:
            warn_msg = ro_viol.format_warning(role_label="release_designer")
            log.warning("ReadOnlyViolation during release design for %s: %s", project.id, warn_msg)
            extra_findings.append({
                "severity": "warning",
                "code": "readonly_violation",
                "recipe": "",
                "message": warn_msg,
            })

        data = getattr(res, "data", None)
        if not isinstance(data, dict):
            extra_findings.append({
                "severity": "warning",
                "code": "invalid_model_output",
                "recipe": "",
                "message": "模型输出不是合法 JSON 对象",
            })
            return {
                "project_id": project.id,
                "draft": None,
                "diff": None,
                "findings": extra_findings,
                "questions": ["模型未返回合法 JSON 对象，请补充更明确的发布方案说明后重新生成。"],
                "base_hash": base_hash,
            }

        def _dedup_questions(items: list[str]) -> list[str]:
            seen_q: set[str] = set()
            out_q: list[str] = []
            for item in items:
                s = str(item or "").strip()
                if s and s not in seen_q:
                    seen_q.add(s)
                    out_q.append(s)
            return out_q

        raw_questions = _dedup_questions(
            data.get("questions") if isinstance(data.get("questions"), list) else []
        )
        confidence = str(data.get("confidence") or "high").strip().lower()
        model_release = data.get("release")

        if confidence == "low":
            if not raw_questions:
                raw_questions = ["当前信息不足或存在歧义（置信度 low），请补充具体的发布驱动、workflow 文件、参数或主机信息后重新生成。"]
            return {
                "project_id": project.id,
                "draft": None,
                "diff": None,
                "findings": extra_findings,
                "questions": raw_questions,
                "base_hash": base_hash,
            }

        merge_res = merge_release_draft(existing_release, model_release)
        if merge_res.errors or merge_res.merged is None:
            for err in merge_res.errors:
                extra_findings.append({
                    "severity": "warning",
                    "code": "invalid_recipe_json",
                    "recipe": "",
                    "message": err,
                })
            err_summary = "；".join(merge_res.errors) or "release 草案结构解析失败"
            questions = _dedup_questions([
                *raw_questions,
                f"草案解析失败（{err_summary}），请补充或明确发布方案细节后重新生成。",
            ])
            return {
                "project_id": project.id,
                "draft": None,
                "diff": None,
                "findings": extra_findings,
                "questions": questions,
                "base_hash": base_hash,
            }

        val_res = validate_release_draft(
            merge_res.merged,
            existing_release=existing_release,
            existing_deploy=project.deploy,
            repo_context=repo_context,
            touched_recipes=merge_res.touched_recipes,
        )
        findings = [*extra_findings, *val_res.findings]
        questions = _dedup_questions([*raw_questions, *val_res.extra_questions])
        diff = build_release_diff(existing_release, val_res.draft)
        return {
            "project_id": project.id,
            "draft": val_res.draft,
            "diff": diff,
            "findings": findings,
            "questions": questions,
            "base_hash": base_hash,
        }

    def _handle_release_design_command(
        self,
        project_id: str,
        design_text: str,
        msg: IncomingMessage,
    ) -> None:
        if not design_text:
            self._post_notification(
                role="supervisor",
                parent_message_id=msg.message_id,
                text=(
                    f"请补充项目 `{project_id}` 的发布方案自然语言说明，例如：\n"
                    f"`发布方案：{project_id} 新增一个 github_workflow 方案调用 release.yml 发版`"
                ),
                dedup_key=f"reldesign-empty-{msg.message_id}",
            )
            return
        self._post_notification(
            role="supervisor",
            parent_message_id=msg.message_id,
            text=f"📋 已收到项目 `{project_id}` 的发布方案起草请求，正在分析仓库配置并生成草案...",
            dedup_key=f"reldesign-ack-{msg.message_id}",
        )
        try:
            result = self.draft_project_release(project_id, design_text)
        except Exception as exc:
            log.exception("Failed to draft release config for %s", project_id)
            self._post_notification(
                role="supervisor",
                parent_message_id=msg.message_id,
                text=f"❌ 为项目 `{project_id}` 起草发布方案失败：{exc}",
                dedup_key=f"reldesign-err-{msg.message_id}",
            )
            return

        self.store.upsert_release_draft_session(
            root_message_id=msg.message_id,
            thread_id=msg.thread_id,
            chat_id=msg.chat_id,
            project_id=project_id,
            base_hash=str(result.get("base_hash") or ""),
            request_history=[design_text],
            draft=result.get("draft"),
            findings=result.get("findings") or [],
            questions=result.get("questions") or [],
            status="DRAFT",
        )
        self._post_notification(
            role="supervisor",
            parent_message_id=msg.message_id,
            text=format_release_draft_markdown(project_id, result),
            dedup_key=f"reldesign-draft-{msg.message_id}",
        )

    def _handle_release_draft_reply(
        self,
        session: ReleaseDraftSession,
        msg: IncomingMessage,
    ) -> None:
        if self.cfg.feishu.owner_open_id and msg.sender_open_id != self.cfg.feishu.owner_open_id:
            log.info(
                "Ignoring non-owner reply in release draft thread %s from %s",
                session.root_message_id,
                msg.sender_open_id,
            )
            return

        raw_reply = msg.text.strip()
        normalized = raw_reply.lower().strip("。！!., ")
        if not raw_reply:
            return

        if session.status in {"APPLIED", "CANCELLED"}:
            if normalized in _TRIVIAL_ACK_WORDS:
                return
            self._post_notification(
                role="supervisor",
                parent_message_id=session.root_message_id,
                text=(
                    f"该发布方案草案会话已结束（状态：`{session.status}`）。"
                    f"如需继续调整，请在群里重新发送 `发布方案：{session.project_id} <说明>`。"
                ),
                dedup_key=f"reldesign-closed-{msg.message_id}",
            )
            return

        if normalized in _CANCEL_RELEASE_DRAFT_WORDS:
            self.store.update_release_draft_session(session.root_message_id, status="CANCELLED")
            self._post_notification(
                role="supervisor",
                parent_message_id=session.root_message_id,
                text=f"已取消项目 `{session.project_id}` 的发布方案草案，未改动任何配置。",
                dedup_key=f"reldesign-cancel-{msg.message_id}",
            )
            return

        if normalized in _APPLY_RELEASE_DRAFT_WORDS:
            draft = session.draft
            if not isinstance(draft, dict):
                self._post_notification(
                    role="supervisor",
                    parent_message_id=session.root_message_id,
                    text="⚠️ 当前会话没有可应用的发布方案草案，请先回复补充说明生成草案。",
                    dedup_key=f"reldesign-nodraft-{msg.message_id}",
                )
                return

            project = self.cfg.projects.get(session.project_id)
            if project is None:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=session.root_message_id,
                    text=f"❌ 项目 `{session.project_id}` 已不存在于配置中，无法应用草案。",
                    dedup_key=f"reldesign-noproj-{msg.message_id}",
                )
                return

            current_hash = compute_release_base_hash(project.release)
            if session.base_hash and current_hash != session.base_hash:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=session.root_message_id,
                    text=(
                        f"⚠️ 拒绝应用：项目 `{project.id}` 的发布配置在起草后已被外部修改（配置哈希已变更）。\n"
                        "为防止盲目覆盖他人改动，请在本话题回复补充说明以基于最新配置重新生成草案。"
                    ),
                    dedup_key=f"reldesign-stale-{msg.message_id}",
                )
                return

            stored_blockers = [f for f in session.findings if f.get("severity") == "blocker"]
            diff_preview = build_release_diff(project.release, draft)
            touched_names = set(diff_preview.get("added") or []) | set(diff_preview.get("modified") or [])
            val_res = validate_release_draft(
                draft,
                existing_release=project.release,
                existing_deploy=project.deploy,
                repo_context=inspect_repo_release_context(self.cfg.repos_dir / project.id),
                touched_recipes=touched_names,
            )
            all_blockers = [f for f in val_res.findings if f.get("severity") == "blocker"]
            if not all_blockers and stored_blockers:
                all_blockers = stored_blockers
            if all_blockers:
                blocker_lines = "\n".join(f"- [阻断] {b.get('message', '')}" for b in all_blockers)
                self._post_notification(
                    role="supervisor",
                    parent_message_id=session.root_message_id,
                    text=(
                        f"🛑 拦截保存：项目 `{project.id}` 的发布方案草案仍存在阻断项，不允许应用：\n"
                        f"{blocker_lines}\n\n请在本话题回复调整方案重新生成，或回复 `取消` 放弃。"
                    ),
                    dedup_key=f"reldesign-blocked-{msg.message_id}",
                )
                return

            cfg_path = self.cfg.config_path or (self.cfg.data_dir / "config.yaml")
            try:
                save_project_release(cfg_path, project.id, val_res.draft)
                reload_config_into(self, cfg_path)
            except Exception as exc:
                log.exception("Failed to save release config for %s", project.id)
                self._post_notification(
                    role="supervisor",
                    parent_message_id=session.root_message_id,
                    text=f"❌ 保存项目 `{project.id}` 发布方案失败：{exc}",
                    dedup_key=f"reldesign-saveerr-{msg.message_id}",
                )
                return

            self.store.update_release_draft_session(
                session.root_message_id,
                draft=val_res.draft,
                base_hash=compute_release_base_hash(val_res.draft),
                status="APPLIED",
            )
            self._post_notification(
                role="supervisor",
                parent_message_id=session.root_message_id,
                text=(
                    f"✅ 已保存项目 `{project.id}` 的发布方案并热生效"
                    f"（默认方案：`{val_res.draft.get('default')}`，共 {len(val_res.draft.get('recipes') or {})} 个方案）。"
                ),
                dedup_key=f"reldesign-applied-{msg.message_id}",
            )
            return

        # Follow-up clarification / refinement inside draft thread
        if normalized in _TRIVIAL_ACK_WORDS:
            return
        self._post_notification(
            role="supervisor",
            parent_message_id=session.root_message_id,
            text=f"📋 已收到补充说明，正在重新起草项目 `{session.project_id}` 的发布方案草案...",
            dedup_key=f"reldesign-redraft-ack-{msg.message_id}",
        )
        history = [*session.request_history, raw_reply]
        combined_text = "\n\n".join(
            f"[第 {idx} 轮需求] {item}" for idx, item in enumerate(history, 1)
        )
        try:
            result = self.draft_project_release(
                session.project_id,
                combined_text,
                previous_draft=session.draft,
            )
        except Exception as exc:
            log.exception("Failed to redraft release config for %s", session.project_id)
            self._post_notification(
                role="supervisor",
                parent_message_id=session.root_message_id,
                text=f"❌ 重新起草项目 `{session.project_id}` 发布方案失败：{exc}",
                dedup_key=f"reldesign-redrafterr-{msg.message_id}",
            )
            return

        self.store.update_release_draft_session(
            session.root_message_id,
            base_hash=str(result.get("base_hash") or ""),
            request_history=history,
            draft=result.get("draft"),
            findings=result.get("findings") or [],
            questions=result.get("questions") or [],
            status="DRAFT",
        )
        self._post_notification(
            role="supervisor",
            parent_message_id=session.root_message_id,
            text=format_release_draft_markdown(session.project_id, result),
            dedup_key=f"reldesign-redraft-{msg.message_id}",
        )

    def _handle_thread_reply(self, task: Task, msg: IncomingMessage) -> None:
        normalized = msg.text.strip().lower().strip("。！!., ")

        # Hard circuit breaker #5: instant cancel at any non-terminal state
        if normalized in _CANCEL_WORDS:
            if task.status in TERMINAL_STATES:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 当前已是终态 `{task.status}`。",
                    dedup_key=f"cancel-noop-{msg.message_id}",
                )
                return
            self.cancel_task(task.id, reason="用户在飞书话题中主动取消")
            return

        if normalized in _STATUS_WORDS:
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=self._format_task_brief(task),
                dedup_key=f"status-{msg.message_id}",
            )
            return

        # Handle AWAITING_RELEASE and RELEASE_FAILED BEFORE TERMINAL_STATES reopen branch
        if task.status == "AWAITING_RELEASE":
            if normalized in _RELEASE_WORDS:
                self.run_post_merge_release(task.id, trigger_msg_id=msg.message_id)
                return
            if normalized in _SKIP_RELEASE_WORDS:
                self.skip_post_merge_release(task.id, reason="用户回复跳过发布")
                return
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=(
                    f"`{task.id}` 代码已合并，正在等待发布确认。"
                    "请回复 `release` 执行发布，或回复 `跳过发布` 归档任务。"
                ),
                dedup_key=f"await-rel-hint-{msg.message_id}",
            )
            return

        if task.status == "RELEASE_FAILED":
            if normalized in _RELEASE_WORDS or normalized in {"retry", "重试"}:
                self.run_post_merge_release(task.id, trigger_msg_id=msg.message_id)
                return
            if normalized in _SKIP_RELEASE_WORDS:
                self.skip_post_merge_release(task.id, reason="用户回复跳过发布")
                return
            if not msg.text.strip() or normalized in _TRIVIAL_ACK_WORDS:
                return
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=(
                    f"`{task.id}` 代码已合并（`{(task.merged_sha or '')[:8]}`）但发布失败。"
                    "请回复 `release` 原地重试发布，或回复 `跳过发布` 归档任务。"
                ),
                dedup_key=f"rel-failed-hint-{msg.message_id}",
            )
            return

        if task.status in TERMINAL_STATES:
            if not msg.allow_terminal_reopen:
                return
            feedback = msg.text.strip()
            if not feedback or normalized in _TRIVIAL_ACK_WORDS:
                return
            if normalized in REOPEN_CONTROL_WORDS:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"`{task.id}` 当前已是终态 `{task.status}`，控制指令 `{feedback}` 已忽略；"
                        "如需重开请直接描述新的反馈。"
                    ),
                    dedup_key=f"terminal-ctrl-ignored-{msg.message_id}",
                )
                return
            claimed = self.store.claim_task_reopen(task.id, feedback)
            if claimed is None:
                return
            reopened_task, prev_worktree_path = claimed
            self.registry.clear_cancel(reopened_task.id)
            self._post_notification(
                role="supervisor",
                parent_message_id=reopened_task.root_message_id,
                text=(
                    f"🔄 已在同一话题重新打开 `{reopened_task.id}`"
                    + (f"（项目：`{reopened_task.project_id}`）" if reopened_task.project_id else "")
                    + "，总指挥正在基于最新主干代码与你的反馈修订方案..."
                ),
                dedup_key=f"reopen-{msg.message_id}",
                fallback_url=task_web_url(self.cfg, reopened_task.id, "plan"),
            )
            self._cleanup_residual_worktree(reopened_task, prev_worktree_path)
            self.run_plan_stage(reopened_task.id)
            return

        if task.status == "QUEUED":
            if task.is_dev_queued:
                ahead = self.store.get_dev_queue_ahead_count(task.id)
                limit = self._project_dev_concurrency(task.project_id)
                slot_hint = f"（并发上限 {limit}，前方 {ahead} 个）" if limit > 0 else f"（前方 {ahead} 个）"
                queued_text = (
                    f"⏳ `{task.id}` 正在排队等待项目 `{task.project_id}` 开发并发槽位{slot_hint}，"
                    "前序任务合入主干或取消释放槽位后将自动基于最新主干开工；如需取消请回复 `cancel`。"
                )
            else:
                queued_text = f"⏳ `{task.id}` 正在排队等待规划并发槽位，前序任务释放槽位后将自动开始规划；如需取消请回复 `cancel`。"
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=queued_text,
                dedup_key=f"queued-{msg.message_id}",
            )
            return

        if task.status in ACTIVE_STATES:
            if task.status == "RELEASING" and normalized in _RELEASE_WORDS:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 发布正在执行中，请勿重复触发。",
                    dedup_key=f"busy-rel-{msg.message_id}",
                )
                return
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=f"`{task.id}` 正在执行 `{task.status}` 阶段，请稍候；如需强停请回复 `stop`。",
                dedup_key=f"busy-{msg.message_id}",
            )
            return

        if task.status == "AWAITING_GO":
            if normalized in _APPROVE_WORDS:
                limit = self._project_dev_concurrency(task.project_id)
                claimed = self.store.claim_awaiting_go(task.id, max_dev_concurrency=limit)
                if claimed is None:
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text=f"`{task.id}` 状态已变化，已忽略重复确认。",
                        dedup_key=f"go-dup-{msg.message_id}",
                    )
                    return
                if claimed.status == "QUEUED":
                    self._notify_task_dev_queued(claimed, trigger_id=msg.message_id)
                    return
                self._start_approved_delivery(task.id, trigger_id=msg.message_id)
            else:
                cmd_tier, rest_text = extract_tier_command(msg.text)
                if cmd_tier is not None:
                    task, _changed, notice = self._apply_manual_tier_change(
                        task, cmd_tier, allow_downgrade=True
                    )
                    if not rest_text:
                        self._post_notification(
                            role="supervisor",
                            parent_message_id=task.root_message_id,
                            text=f"{notice} 回复 `go` 开始执行，或继续提出修改意见。",
                            dedup_key=f"tier-cmd-{msg.message_id}",
                        )
                        return
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text=notice,
                        dedup_key=f"tier-cmd-{msg.message_id}",
                    )
                    feedback_text = rest_text
                else:
                    feedback_text = msg.text.strip()
                self.store.append_user_note(task.id, "PLAN_REVISION", feedback_text)
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 已收到你的修改意见，总指挥正在修订 Plan...",
                    dedup_key=f"revise-{msg.message_id}",
                )
                self.run_plan_stage(task.id)
            return

        if task.status == "NEEDS_USER":
            stage = task.paused_stage or "PLANNING"
            explicit_resume_stage: str | None = None
            if msg.resume_stage is not None:
                requested_stage = str(msg.resume_stage).strip().upper()
                allowed_stages = allowed_resume_stages_for_task(task, self.cfg.projects)
                if requested_stage not in allowed_stages:
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"⚠️ `{task.id}` 当前不支持从 `{requested_stage}` 阶段恢复"
                            f"（允许：{', '.join(allowed_stages) or '无'}）。"
                        ),
                        dedup_key=f"invalid-resume-{msg.message_id}",
                    )
                    return
                stage = requested_stage
                explicit_resume_stage = requested_stage
            # Legacy deploy post-merge retry / skip: code is already merged, only re-run deploy!
            if stage == "RELEASING" and task.merged_sha and str(task.merged_sha).strip():
                if normalized in _SKIP_RELEASE_WORDS:
                    self.skip_post_merge_release(task.id, reason="用户回复跳过部署")
                    return
                ok = self._resume_from_needs_user(
                    task,
                    msg.text.strip(),
                    normalized,
                    msg.mentioned_roles,
                    msg.message_id,
                    resume_stage=explicit_resume_stage,
                )
                if not ok:
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text=f"`{task.id}` 状态已变化，已忽略重复操作。",
                        dedup_key=f"resume-dup-{msg.message_id}",
                    )
                return
            cmd_tier, rest_text = extract_tier_command(msg.text)
            if cmd_tier is not None:
                allow_down = stage == "PLANNING"
                task, _changed, notice = self._apply_manual_tier_change(
                    task, cmd_tier, allow_downgrade=allow_down
                )
                if not rest_text:
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text=f"{notice} 回复 `retry` 或直接给出指示从 `{stage}` 继续执行。",
                        dedup_key=f"tier-cmd-{msg.message_id}",
                    )
                    return
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=notice,
                    dedup_key=f"tier-cmd-{msg.message_id}",
                )
                reply_text = rest_text
                reply_norm = rest_text.strip().lower().strip("。！!., ")
            else:
                reply_text = msg.text.strip()
                reply_norm = normalized
            ok = self._resume_from_needs_user(
                task,
                reply_text,
                reply_norm,
                msg.mentioned_roles,
                msg.message_id,
                resume_stage=explicit_resume_stage,
            )
            if not ok:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 状态已变化，已忽略重复恢复请求。",
                    dedup_key=f"resume-dup-{msg.message_id}",
                )

    def _start_approved_delivery(self, task_id: str, trigger_id: str = "") -> Task:
        task = self.store.get_task(task_id)
        assert task is not None
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=f"`{task.id}` 方案已确认，开始自动执行：开发 → 审核 → 合并发布。",
            dedup_key=f"go-{trigger_id or task.id}",
        )
        return self.run_delivery_stages(task.id)

    def _prepare_needs_user_resume(
        self,
        task: Task,
        msg_text: str,
        normalized: str,
        mentioned_roles: tuple[str, ...],
        trigger_id: str,
        *,
        resume_stage: str | None = None,
    ) -> tuple[Task, Callable[[], Any]] | None:
        stage = str(resume_stage).strip().upper() if resume_stage is not None else (task.paused_stage or "PLANNING")
        if stage == "RELEASING" and task.merged_sha and str(task.merged_sha).strip():
            claimed = self.claim_post_merge_release(task.id, allow_legacy_needs_user=True)
            if claimed is None:
                return None
            if normalized not in _RETRY_WORDS and normalized not in _RELEASE_WORDS and msg_text.strip():
                self.store.append_user_note(task.id, "RELEASING", msg_text.strip())
            return claimed, lambda: self.execute_claimed_release(task.id, claimed, trigger_id=trigger_id)

        if resume_stage is not None:
            target_role = ""
        else:
            target_roles = [r for r in mentioned_roles if r != "supervisor"]
            target_role = target_roles[0] if target_roles else ""
            is_conflict_pause = (
                task.paused_stage == "DEVELOPING" and _is_pending_rebase_conflict(task)
            )
            if target_role == "audit" and task.head_sha and not is_conflict_pause:
                stage = "AUDITING"
            elif target_role == "dev" and task.project_id in self.cfg.projects and task.plan:
                stage = "DEVELOPING"
            elif target_role == "release" and task.pr_url and not is_conflict_pause:
                stage = "RELEASING"
        if stage not in ACTIVE_STATES:
            stage = "PLANNING"

        was_conflict_resume = (
            stage == "DEVELOPING" and _is_pending_rebase_conflict(task)
        )
        prev_rework = task.rework_count
        prev_conflict_rework = int(getattr(task, "conflict_rework_count", 0) or 0)

        claimed = self.store.claim_needs_user_resume(task.id, stage)
        if claimed is None:
            return None
        if normalized not in _RETRY_WORDS and msg_text.strip():
            self.store.append_user_note(
                task.id, f"{stage}@{target_role}" if target_role else stage, msg_text.strip()
            )
        self.registry.clear_cancel(task.id)
        # If paused after hitting max_conflict_rework or max_rework, user guidance grants 1 fresh pass
        if stage == "DEVELOPING":
            if was_conflict_resume and prev_conflict_rework >= self.cfg.pipeline.max_conflict_rework:
                self.store.update_task(
                    task.id,
                    conflict_rework_count=max(0, self.cfg.pipeline.max_conflict_rework - 1),
                )
            elif not was_conflict_resume and prev_rework >= self.cfg.pipeline.max_rework:
                self.store.update_task(
                    task.id,
                    rework_count=max(0, self.cfg.pipeline.max_rework - 1),
                )

        def _run_resumed() -> Task:
            resume_text = (
                f"🔀 `{task.id}` 已收到你的指示，将在原分支交由开发 Bot 解决与最新主干的合并冲突并复测..."
                if was_conflict_resume
                else f"`{task.id}` 已收到你的指示，从 `{stage}` 阶段继续执行..."
            )
            self._post_notification(
                role="supervisor",
                parent_message_id=claimed.root_message_id,
                text=resume_text,
                dedup_key=f"resume-{trigger_id or claimed.updated_at}",
            )
            if stage == "PLANNING":
                return self.run_plan_stage(task.id)
            return self.run_delivery_stages(task.id, start_stage=stage)

        return claimed, _run_resumed

    def _resume_from_needs_user(
        self,
        task: Task,
        msg_text: str,
        normalized: str,
        mentioned_roles: tuple[str, ...],
        trigger_id: str,
        *,
        resume_stage: str | None = None,
    ) -> bool:
        prepared = self._prepare_needs_user_resume(
            task,
            msg_text,
            normalized,
            mentioned_roles,
            trigger_id,
            resume_stage=resume_stage,
        )
        if prepared is None:
            return False
        _, runner = prepared
        runner()
        return True

    def _cleanup_residual_worktree(self, task: Task, worktree_path: str | None) -> None:
        if not worktree_path:
            return
        wt_candidate = Path(worktree_path)
        if task.project_id and task.project_id in self.cfg.projects:
            try:
                with self._mirror_lock(task.project_id):
                    remove_worktree(self.cfg, self.cfg.projects[task.project_id], wt_candidate)
            except Exception:
                log.warning(
                    "Failed to clean residual worktree %s during reopen of %s",
                    wt_candidate,
                    task.id,
                    exc_info=True,
                )
        else:
            try:
                resolved_wt = wt_candidate.resolve()
                allowed_root = self.cfg.worktrees_dir.resolve()
                if resolved_wt != allowed_root and allowed_root in resolved_wt.parents and resolved_wt.exists():
                    shutil.rmtree(resolved_wt, ignore_errors=True)
            except Exception:
                pass

    def prepare_control_action(
        self,
        task_id: str,
        action: str,
        *,
        text: str = "",
        trigger_id: str = "",
        resume_stage: str | None = None,
    ) -> ControlActionResult:
        """Synchronously validate and atomically CAS-claim a Web/API control action."""
        act = str(action or "").strip()
        task = self.store.get_task(task_id)
        if task is None:
            return ControlActionResult(False, 404, f"未找到任务 {task_id}", "")

        if act == "cancel":
            if task.status in TERMINAL_STATES:
                return ControlActionResult(
                    False,
                    409,
                    f"任务已处于终态（{task.status}），无法取消。",
                    task.status,
                )
            reason = str(text or "").strip()
            if not reason or reason.lower() == "cancel":
                reason = "Web Console cancel"
            updated = self.cancel_task(task_id, reason=reason)
            if updated is None:
                latest = self.store.get_task(task_id)
                cur = latest.status if latest else task.status
                return ControlActionResult(
                    False,
                    409,
                    f"任务已处于终态（{cur}），无法取消。",
                    cur,
                )
            return ControlActionResult(True, 200, "任务已取消。", updated.status, None)

        if act == "go":
            limit = self._project_dev_concurrency(task.project_id)
            claimed = self.store.claim_awaiting_go(task_id, max_dev_concurrency=limit)
            if claimed is None:
                latest = self.store.get_task(task_id)
                cur = latest.status if latest else task.status
                return ControlActionResult(
                    False,
                    409,
                    f"当前任务状态为 {cur}，仅在待确认方案（AWAITING_GO）时可批准开工（go）。",
                    cur,
                )
            trig = trigger_id or f"web-go-{uuid.uuid4().hex[:12]}"
            if claimed.status == "QUEUED":
                return ControlActionResult(
                    True,
                    202,
                    "已批准开工，当前项目开发槽位已满，已进入开发排队队列。",
                    claimed.status,
                    lambda: self._notify_task_dev_queued(claimed, trigger_id=trig),
                )
            return ControlActionResult(
                True,
                202,
                "已批准开工，开始执行交付流程。",
                claimed.status,
                lambda: self._start_approved_delivery(task_id, trigger_id=trig),
            )

        if act == "release":
            claimed = self.claim_post_merge_release(task_id, allow_legacy_needs_user=True)
            if claimed is None:
                latest = self.store.get_task(task_id)
                cur = latest.status if latest else task.status
                return ControlActionResult(
                    False,
                    409,
                    f"当前任务状态为 {cur}，无法执行发布（仅待确认发布或发布失败状态可执行）。",
                    cur,
                )
            trig = trigger_id or f"web-rel-{uuid.uuid4().hex[:12]}"
            return ControlActionResult(
                True,
                202,
                "已触发执行发布。",
                claimed.status,
                lambda: self.execute_claimed_release(task_id, claimed, trigger_id=trig),
            )

        if act == "skip_release":
            updated = self.skip_post_merge_release(task_id, reason="Web Console 跳过发布")
            if updated is None:
                latest = self.store.get_task(task_id)
                cur = latest.status if latest else task.status
                return ControlActionResult(
                    False,
                    409,
                    f"当前任务状态为 {cur}，无法跳过发布（仅待确认发布或发布失败状态可执行）。",
                    cur,
                )
            return ControlActionResult(True, 200, "已跳过发布并归档完成。", updated.status, None)

        if act == "retry":
            if task.status == "RELEASE_FAILED":
                claimed = self.claim_post_merge_release(task_id, allow_legacy_needs_user=False)
                if claimed is None:
                    latest = self.store.get_task(task_id)
                    cur = latest.status if latest else task.status
                    return ControlActionResult(
                        False,
                        409,
                        f"当前任务状态为 {cur}，无法重试发布。",
                        cur,
                    )
                trig = trigger_id or f"web-retry-{uuid.uuid4().hex[:12]}"
                return ControlActionResult(
                    True,
                    202,
                    "已触发重试发布。",
                    claimed.status,
                    lambda: self.execute_claimed_release(task_id, claimed, trigger_id=trig),
                )
            if task.status == "NEEDS_USER":
                explicit_rs: str | None = None
                if resume_stage is not None and str(resume_stage).strip() != "":
                    rs = str(resume_stage).strip().upper()
                    allowed = allowed_resume_stages_for_task(task, self.cfg.projects)
                    if rs not in allowed:
                        return ControlActionResult(
                            False,
                            400,
                            f"不允许从阶段 {rs} 恢复（当前允许：{', '.join(allowed) or '无'}）",
                            task.status,
                        )
                    explicit_rs = rs
                trig = trigger_id or f"web-retry-{uuid.uuid4().hex[:12]}"
                msg_text = str(text or "retry")
                norm = msg_text.strip().lower().strip("。！!., ")
                prepared = self._prepare_needs_user_resume(
                    task,
                    msg_text,
                    norm,
                    (),
                    trig,
                    resume_stage=explicit_rs,
                )
                if prepared is None:
                    latest = self.store.get_task(task_id)
                    cur = latest.status if latest else task.status
                    return ControlActionResult(
                        False,
                        409,
                        f"当前任务状态为 {cur}，无法继续重试。",
                        cur,
                    )
                claimed, bg = prepared
                return ControlActionResult(True, 202, "已从断点恢复执行。", claimed.status, bg)
            return ControlActionResult(
                False,
                409,
                f"当前任务状态为 {task.status}，不支持重试（仅暂停待介入或发布失败状态可重试）。",
                task.status,
            )

        if act == "reopen":
            if task.status not in REOPENABLE_TERMINAL_STATES:
                return ControlActionResult(
                    False,
                    409,
                    f"当前状态 {task.status} 不支持同单重开（仅已完成/失败/已取消任务可重开）。",
                    task.status,
                )
            feedback = str(text or "").strip()
            norm_fb = feedback.lower().strip("。！!., ")
            if not feedback or norm_fb in _TRIVIAL_ACK_WORDS or norm_fb in REOPEN_CONTROL_WORDS:
                return ControlActionResult(
                    False,
                    400,
                    "请输入有效的后续反馈内容（不能留空、仅为简单确认词或控制指令）。",
                    task.status,
                )
            claimed = self.store.claim_task_reopen(task_id, feedback)
            if claimed is None:
                latest = self.store.get_task(task_id)
                cur = latest.status if latest else task.status
                return ControlActionResult(
                    False,
                    409,
                    f"当前任务状态为 {cur}，无法重开。",
                    cur,
                )
            reopened_task, prev_worktree_path = claimed
            self.registry.clear_cancel(reopened_task.id)
            trig = trigger_id or f"web-reopen-{uuid.uuid4().hex[:12]}"

            def _run_reopen_bg() -> None:
                self._post_notification(
                    role="supervisor",
                    parent_message_id=reopened_task.root_message_id,
                    text=(
                        f"🔄 已在同一话题重新打开 `{reopened_task.id}`"
                        + (f"（项目：`{reopened_task.project_id}`）" if reopened_task.project_id else "")
                        + "，总指挥正在基于最新主干代码与你的反馈修订方案..."
                    ),
                    dedup_key=f"reopen-{trig}",
                    fallback_url=task_web_url(self.cfg, reopened_task.id, "plan"),
                )
                self._cleanup_residual_worktree(reopened_task, prev_worktree_path)
                self.run_plan_stage(reopened_task.id)

            return ControlActionResult(
                True,
                202,
                "已重新打开任务，正在修订方案。",
                reopened_task.status,
                _run_reopen_bg,
            )

        return ControlActionResult(False, 400, f"不支持的控制动作：{act}", task.status)

    # ------------------------------------------------------------------
    # GitHub Issue lifecycle comment helper (non-blocking, sanitized)
    # ------------------------------------------------------------------
    def notify_issue_lifecycle(
        self,
        task: Task | None,
        event: str,
        *,
        detail: str | None = None,
        matched_by: str | None = None,
        pr_url: str | None = None,
        previous_task_id: str | None = None,
        dedup_key: str | None = None,
    ) -> bool:
        """Post a best-effort, sanitized lifecycle status comment to the linked GitHub Issue."""
        if task is None or task.issue_number is None or not task.project_id:
            return False
        project = self.cfg.projects.get(task.project_id)
        if project is None or not project.github_issues.comment_on_issue:
            return False
        if dedup_key:
            with self._issue_comment_lock:
                if dedup_key in self._issue_comment_sent:
                    return False
                self._issue_comment_sent.add(dedup_key)
        try:
            body = format_issue_lifecycle_comment(
                self.cfg,
                project,
                task,
                event,
                detail=detail,
                matched_by=matched_by,
                pr_url=pr_url,
                previous_task_id=previous_task_id,
            )
            return bool(self._issue_commenter(self.cfg, project, int(task.issue_number), body))
        except Exception as exc:
            log.warning(
                "Issue lifecycle comment failed for task %s (%s#%s, event=%s): %s",
                task.id,
                project.repository,
                task.issue_number,
                event,
                exc,
            )
            return False

    # ------------------------------------------------------------------
    # Cancel / Fail / Status helpers
    # ------------------------------------------------------------------
    def cancel_task(self, task_id: str, reason: str = "cancelled") -> Task | None:
        prev = self.store.get_task(task_id)
        if not prev:
            return None
        updated = self.store.cancel_task_if_active(task_id, reason=reason)
        if updated is None:
            return None
        killed = self.registry.cancel(task_id)
        self.registry.clear_activity(task_id)
        self.store.log_event(task_id, prev.status, "cancelled", f"{reason} (killed_proc={killed})")
        self._log_tier_outcome(task_id, "CANCELLED")
        wt_raw = updated.worktree_path
        if wt_raw:
            wt_path = Path(wt_raw)
            if updated.project_id and updated.project_id in self.cfg.projects:
                try:
                    with self._mirror_lock(updated.project_id):
                        remove_worktree(self.cfg, self.cfg.projects[updated.project_id], wt_path)
                except Exception:
                    log.exception("Worktree cleanup failed for %s", task_id)
            if not wt_path.exists():
                cleared = self.store.clear_worktree_path(task_id)
                if cleared is not None:
                    updated = cleared
        self._post_notification(
            role="supervisor",
            parent_message_id=updated.root_message_id,
            text=f"🛑 `{task_id}` 已终止（{reason}）。" + ("已强杀运行中的子进程。" if killed else ""),
            dedup_key=f"cancelled-{task_id}",
        )
        self.notify_issue_lifecycle(
            updated,
            "cancelled",
            detail=reason,
            dedup_key=f"cancelled-{task_id}",
        )
        if updated.project_id:
            self.drain_dev_queue(updated.project_id)
        return updated

    def _is_task_project_locked(self, task: Task) -> bool:
        return bool(getattr(task, "project_locked", 0) or task.issue_number is not None)

    def _locked_project_id(self, task: Task) -> str | None:
        if self._is_task_project_locked(task) and task.project_id and task.project_id in self.cfg.projects:
            return task.project_id
        return None

    def _check_workflow_executable(self, task_id: str, project: ProjectConfig, stage: str) -> bool:
        reason = workflow_block_reason(project, self.cfg.workflows)
        if reason is None:
            return True
        wf_id = str(project.default_workflow or "standard_delivery").strip()
        wf_status = workflow_execution_status(wf_id, self.cfg.workflows)
        self.store.log_event(
            task_id,
            stage,
            "workflow_blocked",
            f"工作流 `{wf_id}` ({wf_status}) 未接入自动交付，已暂停",
            {
                "project_id": project.id,
                "default_workflow": wf_id,
                "execution_status": wf_status,
            },
        )
        self._pause_for_user(task_id, stage, "supervisor", reason)
        return False

    def fail_task(self, task_id: str, reason: str = "failed") -> None:
        killed = self.registry.cancel(task_id)
        self.registry.clear_activity(task_id)
        task = self.store.get_task(task_id)
        if not task:
            return
        updated = self.store.update_task(task_id, status="FAILED", error_message=reason)
        self.store.log_event(task_id, task.status, "failed", f"{reason} (killed_proc={killed})")
        self._log_tier_outcome(task_id, "FAILED")
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=f"❌ `{task_id}` 执行失败：{reason}",
            dedup_key=f"failed-{task_id}",
            fallback_url=task_web_url(self.cfg, task_id, "logs"),
        )
        self.notify_issue_lifecycle(
            updated,
            "failed",
            detail=reason,
            dedup_key=f"failed-{task_id}",
        )
        if updated.project_id:
            self.drain_dev_queue(updated.project_id)

    # ------------------------------------------------------------------
    # Demand Tiering (S/M/L) & Post-Dev Escalation helpers
    # ------------------------------------------------------------------
    def _is_tier_execution_active(self, task: Task, project: ProjectConfig | None = None) -> bool:
        """Return True when tier-based overrides/escalation should govern execution."""
        if self.cfg.pipeline.triage or self.cfg.pipeline.tiers:
            return True
        if project is not None and project.sensitive_paths:
            return True
        for entry in task.tier_history_list:
            if str(entry.get("source") or "") in {"manual_tag", "manual_command"}:
                return True
        return False

    def _resolve_role_for_tier(
        self,
        task: Task,
        role: str,
        project: ProjectConfig | None = None,
    ) -> tuple[RoleConfig, TierOverrideConfig | None, bool]:
        """Resolve effective RoleConfig and TierOverrideConfig for a stage."""
        tier_active = self._is_tier_execution_active(task, project)
        if not tier_active:
            return self.cfg.role_with_preset(role, task.preset), None, False
        policy = resolve_tier_policy(self.cfg, task.effective_tier)
        if role == "release":
            base = self.cfg.role_with_preset("release", task.preset)
            new_model = policy.release_model or base.model
            new_effort = policy.release_effort or base.effort
            if (new_model, new_effort) != (base.model, base.effort):
                base = replace(base, model=new_model, effort=new_effort)
            return base, policy, True
        if _is_auto_escalated_L(task):
            esc_preset = self.cfg.pipeline.escalation.escalated_effort_preset
            effective_preset = esc_preset if esc_preset is not None else task.preset
        else:
            effective_preset = policy.effort_preset if policy.effort_preset is not None else task.preset
        base = self.cfg.role_with_preset(role, effective_preset)
        if role == "supervisor":
            new_cli = policy.supervisor_cli or base.cli
            new_model = policy.supervisor_model or base.model
            new_effort = policy.supervisor_effort or base.effort
            if (new_cli, new_model, new_effort) != (base.cli, base.model, base.effort):
                base = replace(base, cli=new_cli, model=new_model, effort=new_effort)
        elif role == "dev" and policy.dev_effort:
            base = replace(base, effort=policy.dev_effort)
        elif role == "audit":
            new_cli = policy.audit_cli or base.cli
            new_model = policy.audit_model or base.model
            new_effort = policy.audit_effort or base.effort
            if (new_cli, new_model, new_effort) != (base.cli, base.model, base.effort):
                base = replace(base, cli=new_cli, model=new_model, effort=new_effort)
        return base, policy, True

    def _list_mirror_top_level(self, project: ProjectConfig | None, *, mirror_dir: Path | None = None) -> list[str]:
        if project is None and mirror_dir is None:
            return []
        repo_dir = mirror_dir if (mirror_dir is not None and mirror_dir.is_dir()) else (
            self.cfg.repos_dir / project.id if project is not None else None
        )
        if repo_dir is None or not repo_dir.is_dir():
            return []
        entries: list[str] = []
        try:
            for item in sorted(repo_dir.iterdir(), key=lambda p: p.name):
                if item.name == ".git":
                    continue
                entries.append(f"{item.name}/" if item.is_dir() else item.name)
                if len(entries) >= 200:
                    break
        except OSError:
            return []
        return entries

    def _apply_manual_tier_change(
        self,
        task: Task,
        target_tier: str,
        *,
        allow_downgrade: bool,
    ) -> tuple[Task, bool, str]:
        target = str(target_tier or "").strip().upper()
        if target not in _TIER_RANK:
            return task, False, f"无效档位 `{target_tier}`（仅支持 S / M / L）。"
        cur = task.effective_tier
        if target == cur:
            return task, False, f"`{task.id}` 当前档位已是 `{cur}`。"
        is_upgrade = _TIER_RANK[target] > _TIER_RANK[cur]
        if not is_upgrade and not allow_downgrade:
            return (
                task,
                False,
                f"当前阶段不允许手动降档（降档仅在方案阶段有效，当前档位 `{cur}`）。",
            )
        direction = "升档" if is_upgrade else "降档"
        reason = f"用户手动{direction} {cur} -> {target}"
        history = task.tier_history_list
        history.append(
            {
                "from": cur,
                "to": target,
                "reason": reason,
                "source": "manual_command",
                "at": _utc_now(),
            }
        )
        updated = self.store.update_task(
            task.id,
            tier=target,
            tier_reason=reason,
            tier_history=json.dumps(history, ensure_ascii=False),
        )
        event_kind = "tier_escalated" if is_upgrade else "tier_changed"
        self.store.log_event(
            task.id,
            task.status,
            event_kind,
            reason,
            {"from": cur, "to": target, "reason": reason, "source": "manual_command"},
        )
        return updated, True, f"✅ 已将 `{task.id}` 档位从 `{cur}` {direction}为 `{target}`。"

    def change_task_tier(self, task_id: str, target_tier: str) -> tuple[Task, bool, str]:
        """Synchronously change task tier from Web/API for `AWAITING_GO` or unmerged `NEEDS_USER`."""
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        if task.status == "AWAITING_GO":
            allow_downgrade = True
        elif task.status == "NEEDS_USER" and not (task.merged_sha and str(task.merged_sha).strip()):
            allow_downgrade = str(task.paused_stage or "PLANNING").strip().upper() == "PLANNING"
        else:
            raise TaskStateConflictError(f"当前状态 `{task.status}` 不允许调整任务档位")

        target = str(target_tier or "").strip().upper()
        if target not in _TIER_RANK:
            raise ValueError(f"无效档位 `{target_tier}`（仅支持 S / M / L）")
        cur = task.effective_tier
        if _TIER_RANK[target] < _TIER_RANK[cur] and not allow_downgrade:
            raise ValueError(f"当前阶段不允许降档（降档仅在方案阶段有效，当前档位 `{cur}`）")
        return self._apply_manual_tier_change(task, target, allow_downgrade=allow_downgrade)

    def _ensure_task_tier(
        self,
        task: Task,
        *,
        manual_tier: str | None = None,
        mirror_dir: Path | None = None,
    ) -> Task:
        """Determine and persist task tier once on initial plan; preserve on subsequent re-plans."""
        if task.tier is not None:
            if manual_tier and manual_tier in _TIER_RANK and manual_tier != task.effective_tier:
                task, _, _ = self._apply_manual_tier_change(task, manual_tier, allow_downgrade=True)
            return task

        # 1. Manual priority: #S/#M/#L tag > preset fast/heavy
        m_tier: str | None = None
        m_reason = ""
        m_source = ""
        if manual_tier and manual_tier in _TIER_RANK:
            m_tier = manual_tier
            m_reason = f"手动指定 #{manual_tier}"
            m_source = "manual_tag"
        else:
            req_tag, _ = extract_tier(task.request_text or "")
            if req_tag is not None:
                m_tier = req_tag
                m_reason = f"手动指定 #{req_tag}"
                m_source = "manual_tag"
            elif task.preset == "fast":
                m_tier = "S"
                m_reason = "手动指定 #fast"
                m_source = "manual_preset"
            elif task.preset == "heavy":
                m_tier = "L"
                m_reason = "手动指定 #heavy"
                m_source = "manual_preset"

        # 2. High-risk keyword hard floor -> at least L (when not manually specified)
        hits = match_high_risk_keywords(task.request_text or "")
        rule_floor = "L" if hits else None
        rule_reason = f"命中高风险关键词：{', '.join(hits[:5])}" if hits else ""

        risk_flags: list[str] = []
        meta: dict[str, Any] | None = None
        triage_title = ""

        if m_tier is not None:
            final_tier = m_tier
            final_reason = m_reason
            source = m_source
        else:
            # 3. Model triage (only when triage enabled and triage role configured)
            if self.cfg.pipeline.triage:
                if "triage" not in self.cfg.roles:
                    log.warning("Task %s: pipeline.triage=True but role 'triage' is not configured; skipping", task.id)
                    self.store.log_event(task.id, "PLANNING", "triage_skipped", "未配置 triage 角色")
                    base_tier = "M"
                    base_reason = "未配置 triage 角色，默认 M"
                    base_source = "fallback"
                else:
                    triage_role = self.cfg.roles["triage"]
                    proj = self.cfg.projects.get(task.project_id) if task.project_id else None
                    top_entries = self._list_mirror_top_level(proj, mirror_dir=mirror_dir)
                    triage_prompt = build_triage_prompt(
                        self.cfg,
                        task.request_text,
                        proj,
                        top_level_entries=top_entries,
                        bot_name=triage_role.display_name,
                        custom_system_prompt=triage_role.system_prompt,
                        keyword_hints=hits,
                    )
                    try:
                        triage_res = self.runner.run_structured(
                            task_id=task.id,
                            stage="triage",
                            role_cfg=triage_role,
                            prompt=triage_prompt,
                            schema=TRIAGE_SCHEMA,
                            cwd=self.cfg.data_dir,
                            read_only=True,
                            on_failover=self._make_failover_notifier(task, "supervisor", "triage"),
                            on_heartbeat=self._make_heartbeat_notifier(task, "supervisor", "需求分诊"),
                        )
                    except CancelledError:
                        raise
                    except Exception as exc:
                        err = str(exc).strip() or exc.__class__.__name__
                        log.warning("Task %s model triage failed, falling back to M: %s", task.id, err)
                        self.store.log_event(task.id, "PLANNING", "triage_skipped", f"模型分诊异常：{err[:200]}")
                        base_tier = "M"
                        base_reason = f"模型分诊异常：{err[:80]}"
                        base_source = "fallback"
                    else:
                        data = triage_res.data if isinstance(triage_res.data, dict) else {}
                        raw_tier = str(data.get("tier") or "M").strip().upper()
                        base_tier = raw_tier if raw_tier in _TIER_RANK else "M"
                        base_reason = str(data.get("reason") or "").strip() or f"模型分诊判定 {base_tier}"
                        raw_title = re.sub(r"\s+", " ", str(data.get("title") or "")).strip()[:80]
                        if raw_title:
                            triage_title = raw_title
                        risk_flags = [str(x).strip() for x in (data.get("risk_flags") or []) if str(x).strip()]
                        base_source = "model"
                        meta = _result_meta(triage_res)
            else:
                base_tier = "M"
                base_reason = _DEFAULT_TIER_REASON
                base_source = "default"

            # 4. Keyword floor applies only when there is no model verdict (triage off/failed).
            #    With a model verdict the hits were passed to the model as hints: plain
            #    substring hits ("tokens 消耗", "删除按钮") are too noisy to force L, and
            #    post-dev escalation on sensitive paths still catches real risky changes.
            if base_source == "model":
                rule_floor = None
                if hits:
                    risk_hint = f"关键词提示：{', '.join(hits[:5])}"
                    if risk_hint not in risk_flags:
                        risk_flags.append(risk_hint)
            if rule_floor and _TIER_RANK[rule_floor] > _TIER_RANK[base_tier]:
                final_tier = rule_floor
                final_reason = f"{rule_reason}（原判定 {base_tier}）" if base_source == "model" else rule_reason
                source = "rule"
            else:
                final_tier = base_tier
                if rule_floor:
                    final_reason = f"{base_reason}；{rule_reason}" if base_source == "model" else rule_reason
                    source = base_source if base_source == "model" else "rule"
                else:
                    final_reason = base_reason
                    source = base_source

        entry = {
            "from": None,
            "to": final_tier,
            "reason": final_reason,
            "source": source,
            "at": _utc_now(),
        }
        update_fields: dict[str, Any] = {
            "tier": final_tier,
            "tier_reason": final_reason,
            "tier_history": json.dumps([entry], ensure_ascii=False),
        }
        if triage_title and not (task.title or "").strip():
            update_fields["title"] = triage_title
        updated = self.store.update_task(task.id, **update_fields)
        payload: dict[str, Any] = {
            "tier": final_tier,
            "reason": final_reason,
            "source": source,
            "risk_flags": risk_flags,
        }
        if triage_title:
            payload["title"] = triage_title
        if meta is not None:
            payload["_meta"] = meta
        self.store.log_event(task.id, "PLANNING", "triaged", f"档位 {final_tier}：{final_reason}"[:240], payload)
        src_label = tier_source_label(source)
        display_reason = _DEFAULT_TIER_REASON if source == "default" else final_reason
        triage_text = f"🔍 需求分诊：{final_tier}（{src_label}）· {display_reason}"
        if source == "model" and meta is not None:
            triage_dur = float(meta.get("duration_sec") or 0.0)
            triage_text += f" · {meta['model']} · {triage_dur:.1f}s"
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=triage_text,
            dedup_key=f"triage-{task.id}",
            verbose_only=True,
        )
        return updated

    def _has_plan_been_reviewed(self, task: Task) -> bool:
        plan = task.plan or {}
        review = plan.get("_review")
        if isinstance(review, dict) and str(review.get("status") or "").strip().lower() in {"approve", "revise"}:
            return True
        for ev in self.store.list_events(task.id, limit=500):
            if ev.get("kind") == "plan_review":
                return True
        return False

    def _run_plan_review_once(
        self,
        *,
        task: Task,
        project: ProjectConfig,
        plan: dict[str, Any],
        add_dirs: list[Path],
        attach_paths: list[Path],
        preset: str | None,
        store_stage: str = "PLANNING",
        diff_text: str = "",
        readonly_warnings_sink: list[str] | None = None,
        supervisor_model: str = "",
        supplemental: bool = False,
        dedup_suffix: str = "r1",
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Execute one read-only plan cross-review call via plan_reviewer (reused by plan & escalation)."""
        reviewer_cfg = self.cfg.role_with_preset("plan_reviewer", preset)
        key_prefix = "escalation-review" if supplemental else "plan-review"
        start_text = (
            f"🧐 {reviewer_cfg.model} 正在进行升档补充复核…"
            if supplemental
            else f"🧐 {reviewer_cfg.model} 正在交叉复核方案…"
        )
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=start_text,
            dedup_key=f"{key_prefix}-start-{task.id}-{dedup_suffix}",
            verbose_only=True,
        )
        host_caps = format_host_capabilities(detect_host_capabilities(self.cfg))
        review_prompt = build_plan_review_prompt(
            self.cfg,
            project,
            task.request_text,
            task.user_notes,
            plan,
            memory_context=self.memory.compose_for("plan_reviewer", project.id),
            bot_name=reviewer_cfg.display_name,
            custom_system_prompt=reviewer_cfg.system_prompt,
            host_capabilities=host_caps,
            attachments=[str(p) for p in attach_paths],
            diff_text=diff_text,
        )
        extra_kwargs: dict[str, Any] = {"images": attach_paths} if attach_paths else {}
        try:
            review_res = self.runner.run_structured(
                task_id=task.id,
                stage="plan-review",
                role_cfg=reviewer_cfg,
                prompt=review_prompt,
                schema=PLAN_REVIEW_SCHEMA,
                cwd=self.cfg.data_dir,
                add_dirs=add_dirs,
                read_only=True,
                on_failover=self._make_failover_notifier(task, "plan_reviewer", "plan-review"),
                on_heartbeat=self._make_heartbeat_notifier(task, "plan_reviewer", "方案交叉复核"),
                **extra_kwargs,
            )
        except CancelledError:
            raise
        except Exception as exc:
            reason = str(exc).strip() or exc.__class__.__name__
            log.warning("Task %s plan-review failed, continuing without review: %s", task.id, reason)
            self.store.log_event(task.id, store_stage, "plan_review_skipped", f"复核失败：{reason[:200]}")
            skip_label = "跳过升档补充复核" if supplemental else "跳过交叉复核"
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=f"⏭ {skip_label}：{reason[:200]}",
                dedup_key=f"{key_prefix}-skip-{task.id}-{dedup_suffix}",
                verbose_only=True,
            )
            return None, {"status": "skipped", "reason": reason}

        if readonly_warnings_sink is not None:
            self._record_readonly_violation(task.id, store_stage, reviewer_cfg, review_res, readonly_warnings_sink)

        review_data = review_res.data if isinstance(review_res.data, dict) else {}
        review_status = str(review_data.get("status") or "approve").strip().lower()
        review_summary = str(review_data.get("summary") or "").strip()
        review_issues = [item for item in (review_data.get("issues") or []) if isinstance(item, dict)]
        review_event_payload = dict(review_data)
        review_event_payload["_meta"] = _result_meta(review_res)
        self.store.log_event(
            task.id,
            store_stage,
            "plan_review",
            f"[{review_status}] {review_summary}"[:240],
            review_event_payload,
        )
        review_record = {
            "status": review_status,
            "cli": review_res.cli,
            "model": review_res.model,
            "effort": review_res.effort,
            "duration_sec": review_res.duration_sec,
            "summary": review_summary,
            "issues": review_issues,
            "revised": False,
            "responses": [],
        }
        if review_status == "approve":
            done_prefix = "升档补充复核通过" if supplemental else "交叉复核通过"
            done_text = f"✅ {done_prefix}（{review_res.model} · {review_res.duration_sec:.1f}s）"
        else:
            n_blocker = 0
            n_major = 0
            n_minor = 0
            for item in review_issues:
                sev = str(item.get("severity") or "major").strip().lower()
                if sev == "blocker":
                    n_blocker += 1
                elif sev == "minor":
                    n_minor += 1
                else:
                    n_major += 1
            if supplemental:
                done_text = (
                    f"✏️ 升档补充复核提出 {len(review_issues)} 条修改意见"
                    f"（blocker {n_blocker} / major {n_major} / minor {n_minor}），已转交审计重点核查"
                )
            else:
                sup_model = supervisor_model or (
                    self.cfg.roles["supervisor"].model if "supervisor" in self.cfg.roles else "supervisor"
                )
                done_text = (
                    f"✏️ 交叉复核提出 {len(review_issues)} 条修改意见"
                    f"（blocker {n_blocker} / major {n_major} / minor {n_minor}），已退回 {sup_model} 修订"
                )
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=done_text,
            dedup_key=f"{key_prefix}-done-{task.id}-{dedup_suffix}",
            verbose_only=True,
        )
        return review_data, review_record

    def _format_escalated_review_for_audit(self, review_data: dict[str, Any]) -> str:
        summary = str(review_data.get("summary") or "").strip()
        issues = [item for item in (review_data.get("issues") or []) if isinstance(item, dict)]
        lines = [f"- 复核结论：`revise`", f"- 复核摘要：{summary or '（无）'}"]
        for idx, item in enumerate(issues, 1):
            sev = str(item.get("severity") or "major").strip()
            point = str(item.get("point") or "").strip()
            evidence = str(item.get("evidence") or "").strip()
            suggestion = str(item.get("suggestion") or "").strip()
            lines.append(f"{idx}. [{sev}] {point}")
            if evidence:
                lines.append(f"   - 依据：{evidence}")
            if suggestion:
                lines.append(f"   - 建议：{suggestion}")
        return "\n".join(lines)

    def _maybe_escalate_after_dev(
        self,
        task: Task,
        project: ProjectConfig,
        wt_path: Path,
        base_sha: str | None,
        head_sha: str | None,
        diff_text: str,
        round_num: int,
    ) -> tuple[Task, str]:
        """Inspect actual diff after dev commit and escalate tier monotonically if thresholds/sensitive paths hit."""
        if not self._is_tier_execution_active(task, project):
            return task, ""

        stats: DiffStats = get_diff_numstat(
            self.cfg,
            wt_path,
            base_sha,
            head_sha,
            fallback_diff_text=diff_text,
            default_branch=project.default_branch,
        )
        sensitive_hits = match_sensitive_paths(stats.files, project.sensitive_paths)
        esc = self.cfg.pipeline.escalation
        cur = task.effective_tier
        prod_file_count, prod_total_lines, test_total_lines = _partition_diff_stats(
            stats, esc.test_path_globs
        )

        target = cur
        reason = ""
        if sensitive_hits:
            target = "L"
            reason = f"命中敏感路径：{', '.join(sensitive_hits[:5])}"
        elif prod_file_count > esc.max_files_M or prod_total_lines > esc.max_lines_M:
            target = "L"
            reason = (
                f"改动规模超 M 阈值（业务 {prod_file_count} 文件 / {prod_total_lines} 行"
                f"（另有测试 {test_total_lines} 行未计入），"
                f"上限 {esc.max_files_M} 文件 / {esc.max_lines_M} 行）"
            )
        elif cur == "S" and (prod_file_count > esc.max_files_S or prod_total_lines > esc.max_lines_S):
            target = "M"
            reason = (
                f"改动规模超 S 阈值（业务 {prod_file_count} 文件 / {prod_total_lines} 行"
                f"（另有测试 {test_total_lines} 行未计入），"
                f"上限 {esc.max_files_S} 文件 / {esc.max_lines_S} 行）"
            )

        # Strictly monotonic: never downgrade
        if _TIER_RANK[target] <= _TIER_RANK[cur]:
            return task, ""

        history = task.tier_history_list
        history.append(
            {
                "from": cur,
                "to": target,
                "reason": reason,
                "source": "auto_escalation",
                "at": _utc_now(),
            }
        )
        task = self.store.update_task(
            task.id,
            tier=target,
            tier_reason=reason,
            tier_history=json.dumps(history, ensure_ascii=False),
        )
        self.store.log_event(
            task.id,
            "DEVELOPING",
            "tier_escalated",
            f"档位 {cur} -> {target}：{reason}"[:240],
            {
                "from": cur,
                "to": target,
                "reason": reason,
                "file_count": stats.file_count,
                "total_lines": stats.total_lines,
                "prod_file_count": prod_file_count,
                "prod_total_lines": prod_total_lines,
                "test_total_lines": test_total_lines,
                "sensitive_hits": sensitive_hits,
            },
        )
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=f"⬆️ `{task.id}` 档位已自动从 `{cur}` 升档至 `{target}`（{reason}）。",
            dedup_key=f"tier-escalated-{cur}-{target}-{round_num}-{(head_sha or '')[:8]}",
            verbose_only=True,
        )

        extra_audit_notes = ""
        if target == "L" and not self._has_plan_been_reviewed(task):
            if "plan_reviewer" not in self.cfg.roles:
                self.store.log_event(
                    task.id,
                    "AUDITING",
                    "plan_review_skipped",
                    "升档至 L 但未配置 plan_reviewer 角色",
                )
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text="⏭ 跳过升档补充复核：未配置 plan_reviewer 角色",
                    dedup_key=f"escalation-review-skip-{task.id}-r{round_num}",
                    verbose_only=True,
                )
            else:
                attach_paths = self._extract_attachment_paths(task)
                add_dirs = [wt_path] if wt_path and wt_path.is_dir() else []
                policy = resolve_tier_policy(self.cfg, "L")
                eff_preset = policy.effort_preset if policy.effort_preset is not None else task.preset
                review_data, review_record = self._run_plan_review_once(
                    task=task,
                    project=project,
                    plan=task.plan or {},
                    add_dirs=add_dirs,
                    attach_paths=attach_paths,
                    preset=eff_preset,
                    store_stage="AUDITING",
                    diff_text=diff_text,
                    supplemental=True,
                    dedup_suffix=f"r{round_num}",
                )
                if review_data is not None:
                    updated_plan = dict(task.plan or {})
                    updated_plan["_review"] = review_record
                    task = self.store.update_task(
                        task.id, plan_json=json.dumps(updated_plan, ensure_ascii=False)
                    )
                    if str(review_data.get("status") or "").strip().lower() == "revise":
                        extra_audit_notes = self._format_escalated_review_for_audit(review_data)
        return task, extra_audit_notes

    def _log_tier_outcome(self, task_id: str, final_status: str) -> None:
        """Record terminal tier telemetry event for threshold calibration."""
        task = self.store.get_task(task_id)
        if task is None:
            return
        events = self.store.list_events(task_id, limit=5000)
        history = task.tier_history_list
        tier = task.effective_tier
        initial_tier = str(history[0].get("to") or tier).upper() if history else tier
        if initial_tier not in _TIER_RANK:
            initial_tier = tier
        escalated = any(
            isinstance(item, dict)
            and item.get("from") in _TIER_RANK
            and item.get("to") in _TIER_RANK
            and _TIER_RANK[item["to"]] > _TIER_RANK[item["from"]]
            for item in history
        ) or any(ev.get("kind") == "tier_escalated" for ev in events)

        stage_durations: dict[str, float] = {}
        models: list[str] = []
        seen_models: set[str] = set()
        for ev in events:
            raw_payload = ev.get("payload_json")
            if not raw_payload:
                continue
            try:
                parsed = json.loads(raw_payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(parsed, dict):
                continue
            meta = parsed.get("_meta")
            if not isinstance(meta, dict):
                continue
            dur = meta.get("duration_sec")
            if isinstance(dur, (int, float)):
                st = str(ev.get("stage") or "UNKNOWN")
                stage_durations[st] = round(stage_durations.get(st, 0.0) + float(dur), 3)
            model = str(meta.get("model") or "").strip()
            if model and model not in seen_models:
                seen_models.add(model)
                models.append(model)

        total_duration_sec = round(sum(stage_durations.values()), 3)
        tok_totals = self.store.get_tasks_token_totals([task_id]).get(task_id)
        if tok_totals is not None:
            tokens_summary = {
                "total_tokens": int(tok_totals.get("total_tokens", 0)),
                "non_cached_tokens": int(tok_totals.get("non_cached_tokens", 0)),
                "input_tokens": int(tok_totals.get("input_tokens", 0)),
                "cached_input_tokens": int(tok_totals.get("cached_input_tokens", 0)),
                "output_tokens": int(tok_totals.get("output_tokens", 0)),
            }
        else:
            ev_total = 0
            ev_non_cached = 0
            for ev in events:
                raw_p = ev.get("payload_json")
                if not raw_p:
                    continue
                try:
                    parsed = json.loads(raw_p)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                meta = parsed.get("_meta") if isinstance(parsed, dict) else None
                tmeta = meta.get("tokens") if isinstance(meta, dict) else None
                if isinstance(tmeta, dict):
                    ev_total += int(tmeta.get("total_tokens") or 0)
                    ev_non_cached += int(tmeta.get("non_cached_tokens") or 0)
            tokens_summary = {
                "total_tokens": ev_total,
                "non_cached_tokens": ev_non_cached,
            }
        payload = {
            "tier": tier,
            "initial_tier": initial_tier,
            "escalated": escalated,
            "final_status": final_status,
            "rework_count": int(task.rework_count or 0),
            "stage_durations": stage_durations,
            "total_duration_sec": total_duration_sec,
            "models": models,
            "tokens": tokens_summary,
        }
        self.store.log_event(
            task_id,
            final_status,
            "tier_outcome",
            f"tier={tier} status={final_status} escalated={escalated} rework={task.rework_count} total={total_duration_sec:.1f}s",
            payload,
        )

    def _make_failover_notifier(self, task: Task, role: str, stage_tag: str):
        def _notify(prev_cfg, next_cfg, reason: str) -> None:
            cd = parse_pool_cooldown_reason(reason)
            summary = f"{prev_cfg.cli}/{prev_cfg.model} -> {next_cfg.cli}/{next_cfg.model} ({next_cfg.effort})"
            if cd is not None:
                self.store.log_event(
                    task.id,
                    stage_tag,
                    "model_failover",
                    summary,
                    payload=cd,
                )
                until_dt = _parse_iso_utc(cd.get("cooldown_until"))
                until_local = (
                    until_dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    if until_dt is not None
                    else cd.get("cooldown_until") or "-"
                )
                reason_line = cd.get("reason") or "上游触发 429 / 配额耗尽"
                self._post_notification(
                    role=role,
                    parent_message_id=task.root_message_id,
                    text=(
                        f"🧊 额度池 `{cd['pool_key']}` 已触发熔断冷却（触发模型：`{prev_cfg.cli}/{prev_cfg.model}`）\n"
                        f"- 原因：{reason_line}\n"
                        f"- 预计恢复时间：{until_local}\n"
                        f"- 已自动切换至 `{next_cfg.cli}/{next_cfg.model}` (`{next_cfg.effort}`) 继续执行；冷却期内后续任务将自动跳过该额度池。"
                    ),
                    dedup_key=f"pool-cooldown-{cd['pool_key']}-{cd['cooldown_until']}",
                    verbose_only=True,
                )
                return
            self.store.log_event(
                task.id,
                stage_tag,
                "model_failover",
                summary,
            )
            self._post_notification(
                role=role,
                parent_message_id=task.root_message_id,
                text=(
                    f"⚠️ `{prev_cfg.cli}/{prev_cfg.model}` 当前上游满载，"
                    f"已自动切换至 `{next_cfg.cli}/{next_cfg.model}` (`{next_cfg.effort}`) 继续执行..."
                ),
                dedup_key=f"failover-{stage_tag}-{prev_cfg.model}-{next_cfg.model}-{int(time.time())}",
                verbose_only=True,
            )
        return _notify

    def _make_heartbeat_notifier(self, task: Task, role: str, stage_label: str):
        def _beat(elapsed_sec: int, last_action: str) -> None:
            mins, secs = divmod(elapsed_sec, 60)
            self._post_notification(
                role=role,
                parent_message_id=task.root_message_id,
                text=(
                    f"⏳ `{task.id}` {stage_label}仍在推进中"
                    f"（已运行 {mins}m{secs:02d}s，最近动作：{last_action}）。可随时回复 `stop` 中止。"
                ),
                dedup_key=f"hb-{stage_label}-{elapsed_sec // 60}-{task.updated_at}",
                verbose_only=True,
            )
        return _beat

    def _record_readonly_violation(
        self,
        task_id: str,
        store_stage: str,
        role_cfg: RoleConfig,
        result: Any,
        warnings_sink: list[str],
    ) -> None:
        violation: ReadOnlyViolation | None = getattr(result, "readonly_violation", None)
        if violation is None:
            return
        warning = violation.format_warning(role_cfg.display_name)
        warnings_sink.append(warning)
        self.store.log_event(
            task_id,
            store_stage,
            "readonly_violation",
            warning,
            violation.to_payload(),
        )

    def _rollback_unpushed_sync(
        self,
        task_id: str,
        wt_path: Path | None,
        pre_sync_sha: str | None,
        *,
        reason: str,
    ) -> bool:
        """Rollback an unpushed local merge/rebase commit so RELEASING retry passes checkout verification."""
        try:
            rolled_back = reset_worktree_head(self.cfg, wt_path, pre_sync_sha)
        except Exception as rb_exc:
            log.warning(
                "Failed to rollback worktree %s to %s for task %s: %s",
                wt_path,
                pre_sync_sha,
                task_id,
                rb_exc,
            )
            self.store.log_event(
                task_id,
                "RELEASING",
                "sync_rollback_failed",
                f"回滚 worktree HEAD 至 {(pre_sync_sha or '')[:8]} 失败：{rb_exc}",
            )
            return False
        if rolled_back:
            self.store.log_event(
                task_id,
                "RELEASING",
                "sync_rollback",
                f"已回滚 worktree HEAD 至 {(pre_sync_sha or '')[:8]}（{reason[:200]}）",
            )
        return rolled_back

    def _pause_for_user(self, task_id: str, stage: str, role: str, question: str) -> None:
        self.registry.clear_activity(task_id)
        task = self.store.update_task(
            task_id,
            status="NEEDS_USER",
            paused_stage=stage,
            last_question=question,
        )
        self.store.log_event(task_id, stage, "needs_user", question)
        log.warning("Task %s paused at %s (NEEDS_USER): %s", task_id, stage, question[:200])
        holds_dev_slot = (
            stage in {"DEVELOPING", "AUDITING", "RELEASING"}
            and not (task.merged_sha and str(task.merged_sha).strip())
            and self._project_dev_concurrency(task.project_id) > 0
        )
        slot_hint = (
            f"\n\n⚠️ 提示：暂停中仍占用项目 `{task.project_id}` 的开发并发槽位以防止并发冲突；回复继续执行，或回复 `cancel` 释放槽位。"
            if holds_dev_slot
            else ""
        )
        self._post_notification(
            role=role,
            parent_message_id=task.root_message_id,
            text=(
                f"⏸ `{task_id}` 在 `{stage}` 阶段暂停，需要你拍板：\n\n"
                f"{question}{slot_hint}\n\n"
                "请在当前话题直接回复你的决定（将从断点继续，当前 0 Token 消耗），或回复 `cancel` 终止。"
            ),
            dedup_key=f"pause-{stage}-{task.updated_at}",
            mention_owner=True,
            fallback_url=task_web_url(self.cfg, task_id, "plan"),
        )
        self.notify_issue_lifecycle(
            task,
            "needs_user",
            detail=question,
            dedup_key=f"needs_user-{task_id}-{stage}-{task.updated_at}",
        )

    # ------------------------------------------------------------------
    # Stage 1: Supervisor Plan (agy)
    # ------------------------------------------------------------------
    def run_plan_stage(self, task_id: str, *, manual_tier: str | None = None, from_queue: bool = False) -> Task:
        with self._task_lock(task_id):
            if from_queue:
                if self.registry.is_cancelled(task_id):
                    task = self.store.get_task(task_id)
                    assert task is not None
                    return task
                claimed = self.store.claim_queued_task(task_id)
                if claimed is None:
                    task = self.store.get_task(task_id)
                    assert task is not None
                    return task
                task = claimed
                if self.registry.is_cancelled(task_id):
                    self.store.cancel_claimed_plan_if_planning(task_id)
                    latest = self.store.get_task(task_id)
                    return latest or task
                self._post_notification(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"📋 `{task.id}` 开始方案规划"
                        + (f"（项目：`{task.project_id}`）" if task.project_id else "")
                        + "，总指挥正在读取项目架构并生成方案（Plan）..."
                    ),
                    dedup_key=f"plan-start-{task.id}",
                    fallback_url=task_web_url(self.cfg, task.id, "plan"),
                )
            else:
                task = self.store.get_task(task_id)
                assert task is not None
                if task.status == "CANCELLED":
                    return task
                if task.status == "QUEUED":
                    if self.registry.is_cancelled(task_id):
                        return task
                    claimed = self.store.claim_queued_task(task_id)
                    if claimed is None:
                        latest = self.store.get_task(task_id)
                        assert latest is not None
                        return latest
                    task = claimed
                    if self.registry.is_cancelled(task_id):
                        self.store.cancel_claimed_plan_if_planning(task_id)
                        latest = self.store.get_task(task_id)
                        return latest or task
                else:
                    self.registry.clear_cancel(task_id)
                    task = self.store.update_task(task_id, status="PLANNING", paused_stage=None, error_message=None)
            plan_ro_warnings: list[str] = []

            if self._is_task_project_locked(task):
                if not task.project_id or task.project_id not in self.cfg.projects:
                    self._pause_for_user(
                        task_id,
                        "PLANNING",
                        "supervisor",
                        f"⛔ 任务已锁定项目 `{task.project_id or '-'}`，但该项目已不在当前配置中，已暂停且禁止自动切换到其他项目。请恢复项目配置后回复 `retry`，或 `cancel` 终止。",
                    )
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                if not self._check_workflow_executable(task_id, self.cfg.projects[task.project_id], "PLANNING"):
                    return self.store.get_task(task_id)  # type: ignore[return-value]

            locked_pid = self._locked_project_id(task)

            try:
                add_dirs: list[Path] = []
                mirror_dir: Path | None = None
                if task.project_id and task.project_id in self.cfg.projects:
                    if self.registry.is_cancelled(task_id):
                        raise CancelledError(f"Task {task_id} was cancelled")
                    self.registry.set_activity(task_id, stage="plan", step_label="mirror", activity="同步代码镜像")
                    with self._mirror_lock(task.project_id):
                        mirror = ensure_clean_mirror(self.cfg, self.cfg.projects[task.project_id])
                    mirror_dir = mirror
                    add_dirs.append(mirror)
                else:
                    for pid in self.cfg.projects:
                        repo_dir = self.cfg.repos_dir / pid
                        if repo_dir.is_dir():
                            add_dirs.append(repo_dir)

                if self.registry.is_cancelled(task_id):
                    raise CancelledError(f"Task {task_id} was cancelled")
                task = self._ensure_task_tier(task, manual_tier=manual_tier, mirror_dir=mirror_dir)
                if self.registry.is_cancelled(task_id):
                    raise CancelledError(f"Task {task_id} was cancelled")
                hint_project = self.cfg.projects.get(task.project_id) if task.project_id else None
                role_cfg, _plan_policy, _plan_tier_active = self._resolve_role_for_tier(
                    task, "supervisor", hint_project
                )
                attach_paths = self._extract_attachment_paths(task)
                if attach_paths and self.cfg.attachments_dir.is_dir():
                    add_dirs.append(self.cfg.attachments_dir)
                resume_sid = task.plan_session_id if role_cfg.cli == "agy" else None
                recipes_md = format_recipes_for_prompt(self.cfg, task.project_id)
                release_hint_block = (
                    f"\n\n## 当前项目已登记发布方案（Release Recipes）\n{recipes_md}"
                    if recipes_md
                    else ""
                )
                if task.release_text:
                    release_hint_block += f"\n\n## 原始发布说明\n{task.release_text}"
                lock_hint_block = (
                    f"\n\n## 目标项目锁定\n目标项目已由用户锁定为 `{locked_pid}`，`project_id` 必须为 `{locked_pid}`，严禁切换到其他项目。"
                    if locked_pid
                    else ""
                )
                if resume_sid:
                    latest_note = task.user_notes[-1]["text"] if task.user_notes else ""
                    if latest_note:
                        prompt = (
                            f"请结合用户最新补充/修订意见，直接基于前面已查到的代码与线上事实更新方案并输出严格 JSON：\n"
                            f"用户补充：{latest_note}\n"
                            f"（不要重复之前已经做过的探查，除非绝对必要。更新技术方案时请同步更新面向用户/老板的通俗大白话 `user_brief`，严禁出现文件路径、函数/类名、Schema 字段名与测试命令。若用户修改了发布方式，如「这次不发了」/「只合并」，请同步更新 `release_plan`。）"
                            f"{lock_hint_block}{release_hint_block}"
                        )
                    else:
                        prompt = (
                            "刚才会话因上限暂停。请直接基于前面已经查到的所有代码和线上探查事实，"
                            "不要重复之前的探查，直接收敛并输出最终严格 JSON Plan"
                            "（包含面向用户/老板的通俗大白话 `user_brief`，严禁出现文件路径、函数/类名、Schema 字段名与测试命令）。"
                            f"{lock_hint_block}{release_hint_block}"
                        )
                else:
                    prompt = build_plan_prompt(self.cfg, task.request_text, task.project_id, task.user_notes,
                                               memory_context=self.memory.compose_for("supervisor", task.project_id), bot_name=role_cfg.display_name, custom_system_prompt=role_cfg.system_prompt,
                                               host_capabilities=format_host_capabilities(detect_host_capabilities(self.cfg)),
                                               attachments=[str(p) for p in attach_paths],
                                               release_text=task.release_text or "",
                                               locked_project_id=locked_pid)

                extra_plan_kwargs: dict[str, Any] = {"images": attach_paths} if attach_paths else {}
                res = self.runner.run_structured(
                    task_id=task_id,
                    stage="plan",
                    role_cfg=role_cfg,
                    prompt=prompt,
                    schema=PLAN_SCHEMA,
                    cwd=self.cfg.data_dir,
                    add_dirs=add_dirs,
                    read_only=True,
                    on_failover=self._make_failover_notifier(task, "supervisor", "plan"),
                    resume_session_id=resume_sid,
                    on_session_id=lambda sid: self.store.update_task(task_id, plan_session_id=sid),
                    on_heartbeat=self._make_heartbeat_notifier(task, "supervisor", "方案分析"),
                    **extra_plan_kwargs,
                )
            except CancelledError:
                self.store.cancel_claimed_plan_if_planning(task_id)
                return self.store.get_task(task_id)  # type: ignore[return-value]
            except Exception as exc:
                if self.registry.is_cancelled(task_id):
                    self.store.cancel_claimed_plan_if_planning(task_id)
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                self._pause_for_user(task_id, "PLANNING", "supervisor", f"总指挥生成方案出错：{exc}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

            if self.registry.is_cancelled(task_id):
                self.store.cancel_claimed_plan_if_planning(task_id)
                return self.store.get_task(task_id)  # type: ignore[return-value]
            latest_after_plan = self.store.get_task(task_id)
            if latest_after_plan is not None and latest_after_plan.status == "CANCELLED":
                return latest_after_plan

            self._record_readonly_violation(task_id, "PLANNING", role_cfg, res, plan_ro_warnings)

            plan = res.data
            status = plan.get("status")
            if status in ("needs_user", "blocked"):
                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                q = plan.get("question") or plan.get("summary") or "总指挥需要你补充需求细节。"
                self._pause_for_user(task_id, "PLANNING", "supervisor", f"{q}{ro_suffix}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

            if locked_pid:
                raw_pid = str(plan.get("project_id", "")).strip()
                pid = locked_pid
                plan = dict(plan)
                plan["project_id"] = pid
                if raw_pid != pid:
                    self.store.log_event(
                        task_id,
                        "PLANNING",
                        "project_lock_enforced",
                        f"项目已锁定为 `{pid}`，已强制覆盖模型返回的 `{raw_pid or '(空)'}`",
                        {"locked_project_id": pid, "model_project_id": raw_pid, "stage": "plan"},
                    )
            else:
                pid = str(plan.get("project_id", "")).strip()
            if pid not in self.cfg.projects:
                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                self._pause_for_user(
                    task_id,
                    "PLANNING",
                    "supervisor",
                    f"未能确定目标项目（模型返回 `{pid}`）。请回复具体项目名：`{' / '.join(self.cfg.projects.keys())}`。{ro_suffix}",
                )
                return self.store.get_task(task_id)  # type: ignore[return-value]

            review_record: dict[str, Any] | None = None
            target_project = self.cfg.projects[pid]
            if task.project_id != pid:
                task = self.store.update_task(task_id, project_id=pid)
            if not self._check_workflow_executable(task_id, target_project, "PLANNING"):
                return self.store.get_task(task_id)  # type: ignore[return-value]
            tier_active = self._is_tier_execution_active(task, target_project)
            tier_policy = resolve_tier_policy(self.cfg, task.effective_tier) if tier_active else None
            plan_round = sum(
                1 for ev in self.store.list_events(task_id, limit=500) if ev.get("kind") == "plan_ready"
            ) + 1
            if tier_active:
                want_review = bool(tier_policy and tier_policy.plan_review)
                review_preset = (
                    tier_policy.effort_preset
                    if tier_policy and tier_policy.effort_preset is not None
                    else task.preset
                )
                skip_fast = False
            else:
                want_review = bool(self.cfg.pipeline.plan_review)
                review_preset = task.preset
                skip_fast = task.preset == "fast"

            if want_review:
                if skip_fast:
                    log.info("Task %s uses #fast preset; skipping plan cross-review", task_id)
                    self.store.log_event(task_id, "PLANNING", "plan_review_skipped", "#fast 预设跳过方案交叉复核")
                    review_record = {"status": "skipped", "reason": "#fast 预设跳过复核"}
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text="⏭ 跳过交叉复核：#fast 预设跳过复核",
                        dedup_key=f"plan-review-skip-{task_id}-r{plan_round}",
                        verbose_only=True,
                    )
                elif "plan_reviewer" not in self.cfg.roles:
                    log.warning(
                        "Task %s: plan cross-review enabled but role 'plan_reviewer' is not configured; skipping",
                        task_id,
                    )
                    self.store.log_event(task_id, "PLANNING", "plan_review_skipped", "未配置 plan_reviewer 角色")
                    review_record = {"status": "skipped", "reason": "未配置 plan_reviewer 角色"}
                    self._post_notification(
                        role="supervisor",
                        parent_message_id=task.root_message_id,
                        text="⏭ 跳过交叉复核：未配置 plan_reviewer 角色",
                        dedup_key=f"plan-review-skip-{task_id}-r{plan_round}",
                        verbose_only=True,
                    )
                else:
                    try:
                        review_data, review_record = self._run_plan_review_once(
                            task=task,
                            project=target_project,
                            plan=plan,
                            add_dirs=add_dirs,
                            attach_paths=attach_paths,
                            preset=review_preset,
                            store_stage="PLANNING",
                            readonly_warnings_sink=plan_ro_warnings,
                            supervisor_model=role_cfg.model,
                            supplemental=False,
                            dedup_suffix=f"r{plan_round}",
                        )
                    except CancelledError:
                        return self.store.get_task(task_id)  # type: ignore[return-value]
                    if review_data is not None and review_record.get("status") == "revise":
                        host_caps = format_host_capabilities(detect_host_capabilities(self.cfg))
                        refreshed = self.store.get_task(task_id) or task
                        revise_resume_sid = refreshed.plan_session_id if role_cfg.cli == "agy" else None
                        if revise_resume_sid:
                            revise_prompt = build_plan_revision_prompt(
                                review_data=review_data,
                                locked_project_id=locked_pid,
                            )
                        else:
                            base_plan_prompt = build_plan_prompt(
                                self.cfg,
                                task.request_text,
                                pid,
                                task.user_notes,
                                memory_context=self.memory.compose_for("supervisor", pid),
                                bot_name=role_cfg.display_name,
                                custom_system_prompt=role_cfg.system_prompt,
                                host_capabilities=host_caps,
                                attachments=[str(p) for p in attach_paths],
                                release_text=task.release_text or "",
                                locked_project_id=locked_pid,
                            )
                            revise_prompt = build_plan_revision_prompt(
                                review_data=review_data,
                                base_plan_prompt=base_plan_prompt,
                                previous_plan=plan,
                                locked_project_id=locked_pid,
                            )
                        try:
                            revise_res = self.runner.run_structured(
                                task_id=task_id,
                                stage="plan-revise",
                                role_cfg=role_cfg,
                                prompt=revise_prompt,
                                schema=PLAN_SCHEMA,
                                cwd=self.cfg.data_dir,
                                add_dirs=add_dirs,
                                read_only=True,
                                on_failover=self._make_failover_notifier(task, "supervisor", "plan-revise"),
                                resume_session_id=revise_resume_sid,
                                on_session_id=lambda sid: self.store.update_task(task_id, plan_session_id=sid),
                                on_heartbeat=self._make_heartbeat_notifier(task, "supervisor", "方案修订"),
                                **extra_plan_kwargs,
                            )
                        except CancelledError:
                            return self.store.get_task(task_id)  # type: ignore[return-value]
                        except Exception as exc:
                            reason = str(exc).strip() or exc.__class__.__name__
                            log.warning(
                                "Task %s plan-revise failed, keeping initial plan: %s",
                                task_id,
                                reason,
                            )
                            self.store.log_event(
                                task_id,
                                "PLANNING",
                                "plan_review_skipped",
                                f"方案修订失败：{reason[:200]}",
                            )
                            review_record["revise_error"] = reason
                        else:
                            self._record_readonly_violation(
                                task_id, "PLANNING", role_cfg, revise_res, plan_ro_warnings
                            )
                            revised_plan = revise_res.data
                            revised_status = revised_plan.get("status")
                            if revised_status in ("needs_user", "blocked"):
                                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                                q = revised_plan.get("question") or revised_plan.get("summary") or "总指挥修订方案时需要你补充需求细节。"
                                self._pause_for_user(task_id, "PLANNING", "supervisor", f"{q}{ro_suffix}")
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            if locked_pid:
                                raw_new_pid = str(revised_plan.get("project_id", "")).strip()
                                new_pid = locked_pid
                                revised_plan = dict(revised_plan)
                                revised_plan["project_id"] = new_pid
                                if raw_new_pid != new_pid:
                                    self.store.log_event(
                                        task_id,
                                        "PLANNING",
                                        "project_lock_enforced",
                                        f"方案修订阶段项目已锁定为 `{new_pid}`，已强制覆盖模型返回的 `{raw_new_pid or '(空)'}`",
                                        {"locked_project_id": new_pid, "model_project_id": raw_new_pid, "stage": "plan-revise"},
                                    )
                            else:
                                new_pid = str(revised_plan.get("project_id", "")).strip()
                            if new_pid not in self.cfg.projects:
                                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                                self._pause_for_user(
                                    task_id,
                                    "PLANNING",
                                    "supervisor",
                                    f"未能确定目标项目（模型返回 `{new_pid}`）。请回复具体项目名：`{' / '.join(self.cfg.projects.keys())}`。{ro_suffix}",
                                )
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            responses = [
                                str(item).strip()
                                for item in (revised_plan.get("review_responses") or [])
                                if str(item).strip()
                            ]
                            pid = new_pid
                            plan = revised_plan
                            res = revise_res
                            review_record["revised"] = True
                            review_record["responses"] = responses
                            adopted, rejected = _count_review_responses(responses)
                            self._post_notification(
                                role="supervisor",
                                parent_message_id=task.root_message_id,
                                text=f"📝 方案已按复核意见修订（采纳 {adopted} 条 / 未采纳 {rejected} 条）",
                                dedup_key=f"plan-revise-done-{task_id}-r{plan_round}",
                                verbose_only=True,
                            )
            elif tier_active:
                review_record = {"status": "skipped", "reason": f"{task.effective_tier} 档不需要复核"}

            target_project = self.cfg.projects[pid]
            if not self._check_workflow_executable(task_id, target_project, "PLANNING"):
                return self.store.get_task(task_id)  # type: ignore[return-value]
            validation = validate_release_plan(
                target_project,
                plan.get("release_plan"),
                release_text=task.release_text or "",
            )
            if not validation.ok:
                self.store.update_task(task_id, project_id=pid)
                self.store.log_event(
                    task_id,
                    "PLANNING",
                    "release_plan_invalid",
                    validation.reason or "release_plan validation failed",
                    {"raw_release_plan": plan.get("release_plan"), "reason": validation.reason},
                )
                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                self._pause_for_user(task_id, "PLANNING", "supervisor", f"{validation.question}{ro_suffix}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

            stored_plan = _ensure_plan_user_brief(dict(plan))
            stored_plan["release_plan"] = validation.release_plan
            stored_plan.pop("review_responses", None)
            if review_record is not None:
                stored_plan["_review"] = review_record

            effective_require_approval = bool(
                self.cfg.pipeline.require_plan_approval
                or (task.issue_number is not None and target_project.github_issues.require_approval)
            )
            plan_json_str = json.dumps(stored_plan, ensure_ascii=False)
            plan_title = re.sub(r"\s+", " ", str(stored_plan.get("title") or "")).strip()[:80]
            new_title = plan_title if (plan_title and (not (task.title or "").strip() or bool(task.user_notes))) else None

            self.registry.clear_activity(task_id)
            if effective_require_approval:
                plan_update: dict[str, Any] = {
                    "project_id": pid,
                    "plan_json": plan_json_str,
                    "status": "AWAITING_GO",
                    "last_question": None,
                }
                if new_title is not None:
                    plan_update["title"] = new_title
                task = self.store.update_task(task_id, **plan_update)
            else:
                task = self.store.complete_plan_and_claim_dev(
                    task_id,
                    project_id=pid,
                    plan_json=plan_json_str,
                    title=new_title,
                    max_dev_concurrency=self._project_dev_concurrency(pid),
                )
            plan_payload = dict(stored_plan)
            plan_payload["_meta"] = _result_meta(res)
            self.store.log_event(task_id, "PLANNING", "plan_ready", stored_plan.get("title", ""), plan_payload)
            plan_card_full = self._format_plan_card(
                task, stored_plan, res.duration_sec, res.model, res.effort, readonly_warnings=plan_ro_warnings
            )
            try:
                plan_dir = self.cfg.logs_dir / task_id
                plan_dir.mkdir(parents=True, exist_ok=True)
                (plan_dir / "plan.md").write_text(plan_card_full, encoding="utf-8")
            except Exception:
                log.exception("Failed to write plan.md for %s", task_id)
            plan_card_brief = self._format_plan_card_brief(
                task, stored_plan, res.duration_sec, res.model, res.effort, readonly_warnings=plan_ro_warnings
            )
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=plan_card_brief,
                dedup_key=f"plan-{task.updated_at}",
                mention_owner=effective_require_approval,
                fallback_url=task_web_url(self.cfg, task_id, "plan"),
            )
            if effective_require_approval:
                self.notify_issue_lifecycle(
                    task,
                    "awaiting_go",
                    detail=str(stored_plan.get("user_brief") or stored_plan.get("summary") or stored_plan.get("title") or ""),
                    dedup_key=f"awaiting_go-{task_id}",
                )
            elif task.status == "QUEUED":
                self._notify_task_dev_queued(task, trigger_id=f"auto-{task.id}")

        if not effective_require_approval:
            if task.status == "QUEUED":
                return self.store.get_task(task_id)  # type: ignore[return-value]
            return self.run_delivery_stages(task_id)
        return self.store.get_task(task_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Stages 2 -> 3 -> 4: Dev -> Audit (bounded rework) -> Release
    # ------------------------------------------------------------------
    def run_delivery_stages(self, task_id: str, start_stage: str = "DEVELOPING") -> Task:
        task = self.store.get_task(task_id)
        assert task is not None
        assert task.project_id and task.project_id in self.cfg.projects
        project = self.cfg.projects[task.project_id]

        # Dev, tests, and Audit run in parallel across isolated worktrees (even within the same project,
        # unless project.max_dev_concurrency caps simultaneous unmerged deliveries).
        # Only mirror mutations use the short _mirror_lock, and RELEASING uses the per-project _merge_lock.
        try:
            with self._task_lock(task_id):
                try:
                    return self._run_delivery_locked(task_id, project, start_stage)
                finally:
                    self.registry.clear_activity(task_id)
        finally:
            # Release/drain next queued dev task if this task finished, merged, or terminated
            # (paused NEEDS_USER tasks still hold their slot and will not prematurely trigger next tasks).
            self.drain_dev_queue(project.id)

    def _run_delivery_locked(self, task_id: str, project: ProjectConfig, start_stage: str) -> Task:
        task = self.store.get_task(task_id)
        assert task is not None
        plan = task.plan or {}

        # If code is already merged, never recreate worktree or re-run pre-merge acceptance/merge
        if start_stage == "RELEASING" and task.merged_sha and str(task.merged_sha).strip():
            release_plan = resolve_effective_release_plan(project, task.plan)
            return self._execute_post_merge_release(
                task_id,
                project,
                str(task.merged_sha).strip(),
                release_plan,
            )

        if not self._check_workflow_executable(task_id, project, start_stage):
            return self.store.get_task(task_id)  # type: ignore[return-value]

        # Prepare or reuse isolated worktree (short mirror lock avoids git index.lock contention)
        wt_path: Path | None = Path(task.worktree_path) if task.worktree_path else None
        branch = task.branch_name
        base_sha = task.base_sha
        if not wt_path or not wt_path.exists() or not branch or not base_sha:
            try:
                self.registry.set_activity(task_id, stage="dev", step_label="worktree", activity="创建隔离 Worktree")
                with self._mirror_lock(project.id):
                    wt_path, branch, base_sha = create_worktree(
                        self.cfg, project, task_id, plan.get("title", "task")
                    )
                task = self.store.update_task(
                    task_id,
                    worktree_path=str(wt_path),
                    branch_name=branch,
                    base_sha=base_sha,
                )
            except Exception as exc:
                self._pause_for_user(task_id, "DEVELOPING", "dev", f"创建隔离 worktree 失败：{exc}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

        stage = start_stage
        last_dev_result: dict[str, Any] = {}
        last_diff_text = ""
        last_test_report_text = ""
        last_test_passed = False
        last_failed_test_output = ""
        merge_conflict_note = ""
        if start_stage == "DEVELOPING":
            if _is_pending_rebase_conflict(task):
                try:
                    with self._mirror_lock(project.id):
                        ensure_clean_mirror(self.cfg, project)
                except Exception:
                    pass
                merge_conflict_note = _extract_conflict_note_from_review(task.last_review)
                if not merge_conflict_note:
                    merge_conflict_note = _build_merge_conflict_note(
                        project.default_branch,
                        task.last_question or "",
                        label="上次失败详情",
                        merge_method=self.cfg.pipeline.merge_method,
                    )
            saved_test_output = _extract_test_output_from_review(task.last_review)
            if saved_test_output:
                last_failed_test_output = saved_test_output
        prev_commit_sha: str | None = task.head_sha
        last_incremental_diff = ""
        extra_audit_review_notes = ""
        announced_stages: set[str] = set()
        audit_entry_seq = 0
        release_entry_seq = 0

        # -------- Stages 2 -> 3 -> 4 bounded loop (Dev -> Audit -> Merge Queue with auto conflict bounce-back) --------
        while stage in ("DEVELOPING", "AUDITING", "RELEASING"):
            task = self.store.get_task(task_id)
            assert task is not None
            if task.status == "CANCELLED" or self.registry.is_cancelled(task_id):
                return task

            if stage == "DEVELOPING":
                # Compute the candidate round without persisting it. A runner capacity
                # failure, cancellation, or user-blocked result must be retryable as
                # the same round. Persist only after the model returns a completed
                # development result below.
                round_num = self._next_dev_round(task, persist=False)
                if not merge_conflict_note:
                    merge_conflict_note = _extract_conflict_note_from_review(task.last_review)
                if not last_failed_test_output:
                    last_failed_test_output = _extract_test_output_from_review(task.last_review)
                is_conflict_round = bool(merge_conflict_note)
                task = self.store.update_task(task_id, status="DEVELOPING", paused_stage=None)
                dev_role, _, _ = self._resolve_role_for_tier(task, "dev", project)
                if dev_role.mode == "read_only":
                    block_msg = (
                        f"⛔ 开发 Bot `{dev_role.role}` 当前配置为 `read_only`，但开发阶段需要写入隔离 worktree，"
                        "已阻断执行。请在 Bot 中心将其模式改为 `workspace_write` 后回复 `retry` 继续。"
                    )
                    self.store.log_event(
                        task_id,
                        "DEVELOPING",
                        "bot_access_blocked",
                        f"dev role `{dev_role.role}` mode=read_only blocked",
                        {"role": dev_role.role, "mode": dev_role.mode, "required_access": "workspace_write"},
                    )
                    self._pause_for_user(task_id, "DEVELOPING", "supervisor", block_msg)
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                dev_start_attempt = sum(
                    1
                    for event in self.store.list_events(task_id, limit=10000)
                    if event.get("stage") == "DEVELOPING" and event.get("kind") == "needs_user"
                )
                start_text = (
                    f"🔀 `{task_id}` 开始解决与最新 `{project.default_branch}` 的合并冲突"
                    f"（第 {round_num} 轮 · `{project.id}` · `{dev_role.model}` / `{dev_role.effort}`, 原分支 `{branch}`）..."
                    if is_conflict_round
                    else (
                        f"🛠 `{task_id}` 开始第 {round_num} 轮开发 (`{project.id}` · "
                        f"`{dev_role.model}` / `{dev_role.effort}`, 分支 `{branch}`)..."
                    )
                )
                first_dev_entry = "DEVELOPING" not in announced_stages
                announced_stages.add("DEVELOPING")
                self._post_notification(
                    role="dev",
                    parent_message_id=task.root_message_id,
                    text=start_text,
                    dedup_key=f"dev-start-{round_num}-{dev_start_attempt}-{task.updated_at}",
                    verbose_only=not first_dev_entry,
                )
                original_dev_session = (
                    task.dev_session_id,
                    task.dev_session_model,
                    task.dev_session_at,
                )
                try:
                    warm_sid = _eligible_warm_dev_session(task, dev_role)
                    attach_paths = self._extract_attachment_paths(task)
                    if warm_sid:
                        parts = [
                            "当前分支原有功能已经开发完毕，本轮**仅做合并冲突解决与复测**，不要推倒重写原功能；解完冲突、跑通全部项目测试并输出严格 JSON。"
                            if is_conflict_round
                            else "继续当前工作区的开发任务，基于已有上下文和工作区改动补全剩余步骤、跑完项目测试并输出严格 JSON。"
                        ]
                        review_data = task.last_review if isinstance(task.last_review, dict) else None
                        review_status = str(review_data.get("status") or "").strip() if review_data else ""
                        review_source = str(review_data.get("source") or "").strip() if review_data else ""
                        if (
                            round_num > 1
                            and review_data
                            and review_status != "approved"
                            and not (merge_conflict_note and review_source in _CONFLICT_REVIEW_SOURCES)
                        ):
                            issues = "\n".join(f"- {i}" for i in review_data.get("blocking_issues", []))
                            if issues:
                                parts.append(f"审核打回意见（第 {round_num} 轮修复，必须逐条解决）：\n{issues}")
                        if task.user_notes:
                            parts.append(f"用户最新补充：{task.user_notes[-1]['text']}")
                        if merge_conflict_note:
                            parts.append(
                                f"## 合并队列冲突自动修复（第 {round_num} 轮，必须先合入最新 origin/{project.default_branch} 并保留双方功能）\n"
                                f"{merge_conflict_note[-4000:]}"
                            )
                        if last_failed_test_output:
                            parts.append(
                                f"## 编排器实测失败输出（第 {round_num} 轮修复，必须修复至全绿）\n"
                                "以下是编排器在宿主机真实环境中运行项目测试命令后的失败输出，请直接定位根因并修复：\n"
                                f"```\n{last_failed_test_output[-4000:]}\n```"
                            )
                        dev_prompt = "\n\n".join(parts)
                    else:
                        dev_prompt = build_dev_prompt(
                            project=project,
                            plan=plan,
                            user_notes=task.user_notes,
                            review_feedback=task.last_review if round_num > 1 else None,
                            attempt=round_num,
                            memory_context=self.memory.compose_for("dev", task.project_id),
                            bot_name=dev_role.display_name, custom_system_prompt=dev_role.system_prompt,
                            last_test_output=(last_failed_test_output[-4000:] if last_failed_test_output else ""),
                            attachments=[str(p) for p in attach_paths],
                            merge_conflict_note=merge_conflict_note,
                            merge_method=self.cfg.pipeline.merge_method,
                        )

                    def _save_dev_sid(sid: str) -> None:
                        self.store.update_task(
                            task_id,
                            dev_session_id=sid,
                            dev_session_model=dev_role.model,
                            dev_session_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        )

                    extra_dev_kwargs: dict[str, Any] = {"images": attach_paths} if attach_paths else {}
                    dev_res = self.runner.run_structured(
                        task_id=task_id,
                        stage=f"dev-r{round_num}",
                        role_cfg=dev_role,
                        prompt=dev_prompt,
                        schema=DEV_SCHEMA,
                        cwd=wt_path,
                        read_only=False,
                        on_failover=self._make_failover_notifier(task, "dev", f"dev-r{round_num}"),
                        resume_session_id=warm_sid,
                        on_session_id=_save_dev_sid,
                        on_heartbeat=self._make_heartbeat_notifier(
                            task, "dev", "合并冲突解决" if is_conflict_round else f"第{round_num}轮开发"
                        ),
                        **extra_dev_kwargs,
                    )
                    if dev_res.cli == "codex" and dev_res.session_id and dev_res.model == dev_role.model:
                        _save_dev_sid(dev_res.session_id)
                except CancelledError:
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                except (ModelCapacityError, ModelRateLimitError) as exc:
                    if not exc.had_progress:
                        self.store.update_task(
                            task_id,
                            dev_session_id=original_dev_session[0],
                            dev_session_model=original_dev_session[1],
                            dev_session_at=original_dev_session[2],
                        )
                    prefix = "⚠️ 上游 429 频率/配额限流暂停（本轮未计入开发次数，请稍候再回复 `继续`）：" if isinstance(exc, ModelRateLimitError) else "开发执行异常："
                    self._pause_for_user(task_id, "DEVELOPING", "dev", f"{prefix}{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                except Exception as exc:
                    self._pause_for_user(task_id, "DEVELOPING", "dev", f"开发执行异常：{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                last_dev_result = dev_res.data
                if last_dev_result.get("status") in ("needs_user", "blocked"):
                    q = last_dev_result.get("question") or last_dev_result.get("summary") or "开发遇到阻塞，需要你确认。"
                    self._pause_for_user(task_id, "DEVELOPING", "dev", q)
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                # The development turn has completed and is entering commit/test.
                # Only now make the round durable so interrupted capacity attempts do
                # not consume a round number.
                task = self.store.update_task(task_id, dev_round=round_num)

                # Commit worktree & check Hard Circuit Breaker #3 (empty / identical diff)
                try:
                    commit_msg = f"{task_id}: {plan.get('title', 'update')} (r{round_num})"
                    commit_prev_sha = prev_commit_sha
                    head_sha, diff_text, diff_hash = commit_worktree_changes(
                        self.cfg, wt_path, base_sha, commit_msg, default_branch=project.default_branch
                    )
                    base_advanced = False
                    if wt_path and (wt_path / ".git").exists():
                        resolved_base = resolve_merge_base(
                            self.cfg, wt_path, base_sha, head_sha, default_branch=project.default_branch
                        )
                        if resolved_base and resolved_base != base_sha:
                            base_sha = resolved_base
                            base_advanced = True
                            task = self.store.update_task(task_id, base_sha=base_sha)
                    if commit_prev_sha and commit_prev_sha != head_sha:
                        if base_advanced:
                            last_incremental_diff = get_merge_conflict_diff(self.cfg, wt_path, head_sha)
                        else:
                            last_incremental_diff = get_diff_between(self.cfg, wt_path, commit_prev_sha, head_sha)
                    prev_commit_sha = head_sha
                except Exception as exc:
                    self._pause_for_user(task_id, "DEVELOPING", "dev", f"提交代码失败：{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                if self.cfg.pipeline.abort_on_empty_diff and not diff_hash:
                    self._pause_for_user(
                        task_id,
                        "DEVELOPING",
                        "dev",
                        f"🛑 无进展熔断：第 {round_num} 轮开发未产生任何代码改动（diff 为空）。\n"
                        f"开发说明：{last_dev_result.get('summary', '无')}",
                    )
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                conflict_resolved_new_commit = bool(
                    is_conflict_round and ((commit_prev_sha and head_sha != commit_prev_sha) or base_advanced)
                )
                if (
                    self.cfg.pipeline.abort_on_identical_diff
                    and task.last_diff_hash
                    and diff_hash == task.last_diff_hash
                    and not conflict_resolved_new_commit
                ):
                    self._pause_for_user(
                        task_id,
                        "DEVELOPING",
                        "dev",
                        f"🛑 重复改动熔断：第 {round_num} 轮返工产出的 diff 与上一轮完全一致（原地打转），已立刻停机止损。",
                    )
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                # Independently run project tests (never trust model self-reports)
                self.registry.set_activity(task_id, stage="dev", step_label=f"test-r{round_num}", activity="执行编排器独立测试")
                test_report = run_project_tests(self.cfg, project, wt_path)
                test_run_entry = self._record_test_run(
                    task_id, project, test_report, round_num=round_num, stage="DEVELOPING"
                )
                last_diff_text = diff_text
                last_test_report_text = test_report.output or test_report.summary
                last_test_passed = test_report.passed

                if not test_report.passed:
                    truncated_test_out = (test_report.output or test_report.summary)[-4000:]
                    persisted_test_review = _build_test_failed_review(
                        task.last_review,
                        test_report.summary,
                        truncated_test_out,
                        source="test_failed",
                        preserve_existing_blocking=True,
                    )
                    task = self.store.update_task(
                        task_id,
                        head_sha=head_sha,
                        last_diff_hash=diff_hash,
                        last_review_json=json.dumps(persisted_test_review, ensure_ascii=False),
                    )
                    self.store.log_event(
                        task_id,
                        "DEVELOPING",
                        "test_failed",
                        f"r{round_num} sha={head_sha[:8]} {test_report.summary}",
                        {
                            "dev": last_dev_result,
                            "tests": test_report.summary,
                            "output": truncated_test_out,
                            "test_run": test_run_entry,
                            "_meta": _result_meta(dev_res),
                        },
                    )
                    if task.rework_count >= self.cfg.pipeline.max_rework:
                        self._pause_for_user(
                            task_id,
                            "DEVELOPING",
                            "dev",
                            f"🛑 已达最大返工上限（{self.cfg.pipeline.max_rework} 轮），编排器实测仍未通过。\n"
                            f"实测摘要：{test_report.summary}\n"
                            f"失败输出：\n{truncated_test_out}",
                        )
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    new_rework = task.rework_count + 1
                    self.store.update_task(task_id, rework_count=new_rework)
                    last_failed_test_output = test_report.output or test_report.summary
                    self._post_notification(
                        role="dev",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"⚠️ 编排器实测未通过，跳过本轮审核，直接退回开发 Bot 修复。"
                            f"（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工）\n"
                            f"- {test_report.summary}"
                        ),
                        dedup_key=f"test-failed-{round_num}-{head_sha[:8]}",
                        verbose_only=True,
                    )
                    stage = "DEVELOPING"
                    continue

                last_failed_test_output = ""
                merge_conflict_note = ""

                # Push & open/update GitHub PR
                try:
                    self.registry.set_activity(task_id, stage="dev", step_label=f"pr-r{round_num}", activity="推送分支与更新 PR")
                    issue_section = ""
                    close_section = ""
                    if task.issue_number is not None:
                        issue_ref = task.issue_url or f"#{task.issue_number}"
                        issue_section = f"**关联 Issue**：{issue_ref}\n\n"
                        if project.github_issues.auto_close:
                            close_section = f"\nCloses #{task.issue_number}\n"
                    pr_body = (
                        f"## DevFlow Task `{task_id}`\n\n"
                        f"{issue_section}"
                        f"**需求**：{task.request_text}\n\n"
                        f"**方案摘要**：{plan.get('summary', '')}\n\n"
                        f"**开发摘要 (r{round_num})**：{last_dev_result.get('summary', '')}\n\n"
                        f"**编排器独立测试**：{test_report.summary}\n"
                        f"{close_section}"
                    )
                    pr_number, pr_url = push_and_upsert_pr(
                        self.cfg, project, wt_path, branch, f"[{task_id}] {plan.get('title', 'DevFlow PR')}", pr_body
                    )
                except Exception as exc:
                    self._pause_for_user(task_id, "DEVELOPING", "dev", f"推送分支或创建 PR 失败：{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                dev_done_updates: dict[str, Any] = {
                    "head_sha": head_sha,
                    "last_diff_hash": diff_hash,
                    "pr_number": pr_number,
                    "pr_url": pr_url,
                }
                should_clean_review, cleaned_review_json = _clear_stale_test_review_fields(task.last_review)
                if should_clean_review:
                    dev_done_updates["last_review_json"] = cleaned_review_json
                task = self.store.update_task(task_id, **dev_done_updates)
                self.store.log_event(
                    task_id,
                    "DEVELOPING",
                    "dev_done",
                    f"r{round_num} sha={head_sha[:8]} tests={test_report.passed} pr=#{pr_number}",
                    {
                        "dev": last_dev_result,
                        "tests": test_report.summary,
                        "test_run": test_run_entry,
                        "_meta": _result_meta(dev_res),
                    },
                )
                done_header = (
                    f"✅ 合并冲突已解决并通过测试（第 {round_num} 轮 · `{dev_res.model}` / `{dev_res.effort}`, 耗时 {dev_res.duration_sec}s）"
                    if is_conflict_round
                    else f"✅ 第 {round_num} 轮开发完成（`{dev_res.model}` / `{dev_res.effort}`, 耗时 {dev_res.duration_sec}s）"
                )
                done_tail = "移交审计 Bot 复核冲突解决结果。" if is_conflict_round else "移交审计 Bot 独立审查。"
                self._post_notification(
                    role="dev",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"{done_header}\n"
                        f"- 摘要：{last_dev_result.get('summary', '')}\n"
                        f"- 实测：{test_report.summary}\n"
                        f"- Commit：`{head_sha[:8]}`\n"
                        f"- PR：{pr_url}\n"
                        f"{done_tail}"
                    ),
                    dedup_key=f"dev-done-{round_num}-{head_sha[:8]}",
                    verbose_only=True,
                )
                try:
                    task, escalated_notes = self._maybe_escalate_after_dev(
                        task, project, wt_path, base_sha, head_sha, diff_text, round_num
                    )
                    if escalated_notes:
                        extra_audit_review_notes = escalated_notes
                except CancelledError:
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                stage = "AUDITING"

            if stage == "AUDITING":
                round_num = max(task.dev_round, task.rework_count + 1)
                task = self.store.update_task(task_id, status="AUDITING", paused_stage=None)
                audit_role, audit_policy, audit_tier_active = self._resolve_role_for_tier(task, "audit", project)
                audit_mode = (
                    (audit_policy.audit_mode or "full")
                    if (audit_tier_active and audit_policy is not None)
                    else "full"
                )
                audit_ro_warnings: list[str] = []
                audit_entry_seq += 1
                first_audit_entry = "AUDITING" not in announced_stages
                announced_stages.add("AUDITING")
                audit_pr_suffix = f", PR #{task.pr_number}" if task.pr_number else ""
                self._post_notification(
                    role="audit",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"🔍 `{task_id}` 开始代码审计（第 {round_num} 轮 · `{project.id}` · "
                        f"`{audit_role.model}` / `{audit_role.effort}`{audit_pr_suffix}）..."
                    ),
                    dedup_key=f"audit-start-{round_num}-{audit_entry_seq}-{(task.head_sha or '')[:8]}-{task.updated_at}",
                    verbose_only=not first_audit_entry,
                )

                # If resuming directly into AUDITING after restart, reconstruct diff & test report
                if not last_diff_text and task.head_sha and base_sha:
                    if wt_path and (wt_path / ".git").exists():
                        resolved_base = resolve_merge_base(
                            self.cfg, wt_path, base_sha, task.head_sha, default_branch=project.default_branch
                        )
                        if resolved_base and resolved_base != base_sha:
                            base_sha = resolved_base
                            task = self.store.update_task(task_id, base_sha=base_sha)
                    _, last_diff_text, _ = commit_worktree_changes(
                        self.cfg, wt_path, base_sha, f"{task_id}: resume", default_branch=project.default_branch
                    )
                    tr = run_project_tests(self.cfg, project, wt_path)
                    self._record_test_run(task_id, project, tr, round_num=round_num, stage="AUDITING")
                    last_test_report_text = tr.output or tr.summary
                    last_test_passed = tr.passed

                try:
                    audit_prompt = build_audit_prompt(
                        project=project,
                        plan=plan,
                        dev_result=last_dev_result,
                        diff_text=last_diff_text,
                        test_report=last_test_report_text,
                        attempt=round_num,
                        memory_context=self.memory.compose_for("audit", task.project_id),
                        bot_name=audit_role.display_name, custom_system_prompt=audit_role.system_prompt,
                        previous_reviews=self._collect_previous_reviews(task_id),
                        incremental_diff=last_incremental_diff if round_num > 1 else "",
                        host_capabilities=format_host_capabilities(detect_host_capabilities(self.cfg)),
                        audit_mode=audit_mode,
                        extra_review_notes=extra_audit_review_notes,
                    )
                    extra_audit_review_notes = ""
                    audit_res = self.runner.run_structured(
                        task_id=task_id,
                        stage=f"audit-r{round_num}",
                        role_cfg=audit_role,
                        prompt=audit_prompt,
                        schema=AUDIT_SCHEMA,
                        cwd=wt_path,
                        read_only=True,
                        on_failover=self._make_failover_notifier(task, "audit", f"audit-r{round_num}"),
                        on_heartbeat=self._make_heartbeat_notifier(task, "audit", f"第{round_num}轮审核"),
                    )
                except CancelledError:
                    return self.store.get_task(task_id)  # type: ignore[return-value]
                except Exception as exc:
                    self._pause_for_user(task_id, "AUDITING", "audit", f"代码审查执行异常：{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                self._record_readonly_violation(task_id, "AUDITING", audit_role, audit_res, audit_ro_warnings)
                ro_suffix = ("\n" + "\n".join(audit_ro_warnings)) if audit_ro_warnings else ""
                raw_audit_data = dict(audit_res.data)
                model_verdict = str(raw_audit_data.get("status") or "unknown")
                final_verdict = model_verdict
                overridden_by_tests = False
                blocking_issues = list(raw_audit_data.get("blocking_issues") or [])
                non_blocking_notes = list(raw_audit_data.get("non_blocking_notes") or [])

                # Hard guard: never approve if independent tests failed — compute BEFORE persisting!
                if final_verdict == "approved" and not last_test_passed:
                    final_verdict = "changes_requested"
                    overridden_by_tests = True
                    if "编排器独立测试未通过，禁止合并。" not in blocking_issues:
                        blocking_issues.append("编排器独立测试未通过，禁止合并。")

                audit_record: dict[str, Any] = {
                    "status": final_verdict,
                    "final_verdict": final_verdict,
                    "model_verdict": model_verdict,
                    "overridden_by_tests": overridden_by_tests,
                    "test_passed": bool(last_test_passed),
                    "stage": "AUDITING",
                    "source": "audit",
                    "round": round_num,
                    "summary": str(raw_audit_data.get("summary") or ""),
                    "blocking_issues": blocking_issues,
                    "non_blocking_notes": non_blocking_notes,
                    "question": str(raw_audit_data.get("question") or ""),
                    "cli": str(getattr(audit_res, "cli", "") or ""),
                    "model": str(getattr(audit_res, "model", "") or ""),
                    "effort": str(getattr(audit_res, "effort", "") or ""),
                    "duration_sec": getattr(audit_res, "duration_sec", 0.0),
                }
                if overridden_by_tests and last_test_report_text:
                    audit_record["test_output"] = last_test_report_text[-4000:]
                audit_json = json.dumps(audit_record, ensure_ascii=False)
                self.store.update_task(
                    task_id,
                    last_review_json=audit_json,
                    audit_review_json=audit_json,
                )
                audit_payload = dict(audit_record)
                audit_payload["_meta"] = _result_meta(audit_res)
                self.store.log_event(task_id, "AUDITING", final_verdict, audit_record["summary"], audit_payload)

                verdict = final_verdict
                audit_data = audit_record
                if verdict in ("needs_user", "blocked"):
                    q = audit_data.get("question") or audit_data.get("summary") or "审查发现需你决策的问题。"
                    self._pause_for_user(task_id, "AUDITING", "audit", f"{q}{ro_suffix}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                if verdict == "approved":
                    notes = audit_data.get("non_blocking_notes") or []
                    note_str = ("\n- 建议（非阻塞）：" + "；".join(notes[:3])) if notes else ""
                    self._post_notification(
                        role="audit",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"🔍 审核通过（LGTM · `{audit_res.model}` / `{audit_res.effort}`, {audit_res.duration_sec}s）\n"
                            f"- 结论：{audit_data.get('summary', '')}{note_str}{ro_suffix}\n"
                            "移交发布 Bot 合并并部署。"
                        ),
                        dedup_key=f"audit-pass-{round_num}-{(task.head_sha or '')[:8]}",
                        verbose_only=not bool(audit_ro_warnings),
                    )
                    stage = "RELEASING"
                    continue

                # changes_requested -> check Hard Circuit Breaker #1 (max_rework)
                issues = audit_data.get("blocking_issues") or [audit_data.get("summary", "存在阻塞问题")]
                issues_md = "\n".join(f"  - {i}" for i in issues)
                if task.rework_count >= self.cfg.pipeline.max_rework:
                    self._pause_for_user(
                        task_id,
                        "DEVELOPING",
                        "audit",
                        f"🛑 已达最大返工上限（{self.cfg.pipeline.max_rework} 轮），停止自动循环防烧 Token。\n"
                        f"PR：{task.pr_url}\n"
                        f"本轮审查阻塞项：\n{issues_md}{ro_suffix}",
                    )
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                new_rework = task.rework_count + 1
                self.store.update_task(task_id, rework_count=new_rework)
                self._post_notification(
                    role="audit",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"⚠️ 第 {round_num} 轮审查打回（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工）\n"
                        f"- 摘要：{audit_data.get('summary', '')}\n"
                        f"- 阻塞项：\n{issues_md}{ro_suffix}\n"
                            "退回开发 Bot 修复。"
                    ),
                    dedup_key=f"audit-reject-{round_num}-{(task.head_sha or '')[:8]}",
                    verbose_only=not bool(audit_ro_warnings),
                )
                stage = "DEVELOPING"

            # -------- Stage 4: Release (Per-project Merge Queue + auto-rebase + auto conflict bounce-back) --------
            if stage == "RELEASING":
                merge_lock = self._merge_lock(project.id)
                if not merge_lock.acquire(blocking=False):
                    self.registry.set_activity(task_id, stage="release", step_label="merge-queue", activity="等待项目合并队列")
                    self._post_notification(
                        role="release",
                        parent_message_id=task.root_message_id,
                        text=f"⏳ `{project.id}` 正在合并/部署另一个任务，已进入合并队列等待自动完成...",
                        dedup_key=f"merge-queued-{task_id}",
                        verbose_only=True,
                    )
                    merge_lock.acquire()
                bounce_to_dev = False
                post_merge_ctx: tuple[str, dict[str, Any], Any, list[str]] | None = None
                try:
                    task = self.store.update_task(task_id, status="RELEASING", paused_stage=None)
                    assert task.head_sha and task.pr_number and task.pr_url
                    rel_role, _, _ = self._resolve_role_for_tier(task, "release", project)
                    release_entry_seq += 1
                    first_release_entry = "RELEASING" not in announced_stages
                    announced_stages.add("RELEASING")
                    rel_pr_suffix = f" · PR #{task.pr_number}" if task.pr_number else ""
                    self._post_notification(
                        role="release",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"🧪 `{task_id}` 开始发布验收与合并（`{project.id}` · "
                            f"`{rel_role.model}` / `{rel_role.effort}`{rel_pr_suffix}）..."
                        ),
                        dedup_key=f"release-stage-start-{release_entry_seq}-{(task.head_sha or '')[:8]}-{task.updated_at}",
                        verbose_only=not first_release_entry,
                    )

                    try:
                        verify_release_checkout(self.cfg, wt_path, task.head_sha, task_id, project.id)
                    except Exception as exc:
                        self._pause_for_user(task_id, "RELEASING", "release", f"发布实测验收异常：{exc}")
                        return self.store.get_task(task_id)

                    # Auto-sync with latest default branch (3-way merge by default; rebase if merge_method=='rebase')
                    if wt_path and wt_path.exists() and task.branch_name:
                        use_rebase_mode = str(self.cfg.pipeline.merge_method or "squash").strip().lower() == "rebase"
                        sync_verb = "rebase" if use_rebase_mode else "合并"
                        try:
                            with self._mirror_lock(project.id):
                                synced, new_sha, new_base = rebase_worktree_onto_default(
                                    self.cfg, project, wt_path, task.branch_name, push=False
                                )
                        except Exception as exc:
                            err_text = str(exc)
                            is_conflict = (
                                isinstance(exc, MergeConflictError)
                                or ("合并冲突" in err_text)
                                or ("CONFLICT" in err_text)
                            )
                            if not is_conflict:
                                self.store.log_event(task_id, "RELEASING", "merge_sync_error", err_text[:300])
                                self._pause_for_user(
                                    task_id,
                                    "RELEASING",
                                    "release",
                                    f"🛑 主干同步失败（非冲突异常），已暂停人工排查：\n{exc}",
                                )
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            self.store.log_event(task_id, "RELEASING", "merge_conflict", err_text[:300])
                            merge_conflict_note = _build_merge_conflict_note(
                                project.default_branch,
                                err_text,
                                label="冲突详情",
                                merge_method=self.cfg.pipeline.merge_method,
                            )
                            conflict_review = {
                                "status": "changes_requested",
                                "source": "merge_conflict",
                                "summary": f"合并队列与最新 {project.default_branch} 存在代码冲突，需解决冲突并复测",
                                "blocking_issues": [merge_conflict_note],
                                "non_blocking_notes": [],
                                "question": "",
                            }
                            conflict_review_json = json.dumps(conflict_review, ensure_ascii=False)
                            max_conflict = int(self.cfg.pipeline.max_conflict_rework)
                            cur_conflict = int(getattr(task, "conflict_rework_count", 0) or 0)
                            if cur_conflict >= max_conflict:
                                self.store.update_task(task_id, last_review_json=conflict_review_json)
                                self._pause_for_user(
                                    task_id,
                                    "DEVELOPING",
                                    "release",
                                    f"🛑 合并队列与最新 `{project.default_branch}` 合并冲突已达上限（{max_conflict} 轮）：\n{exc}",
                                )
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            new_conflict_rework = cur_conflict + 1
                            task = self.store.update_task(
                                task_id,
                                conflict_rework_count=new_conflict_rework,
                                last_review_json=conflict_review_json,
                            )
                            self._post_notification(
                                role="release",
                                parent_message_id=task.root_message_id,
                                text=(
                                    f"⚠️ 合并队列检测到与最新 `{project.default_branch}` 存在冲突，"
                                    f"已自动退回开发 Bot 解决冲突并复测（第 {new_conflict_rework}/{max_conflict} 次冲突返工）。"
                                ),
                                dedup_key=f"merge-conflict-bounce-{new_conflict_rework}-{(task.head_sha or '')[:8]}",
                                verbose_only=True,
                            )
                            stage = "DEVELOPING"
                            bounce_to_dev = True
                        if bounce_to_dev:
                            continue
                        if synced and new_sha:
                            pre_sync_sha = task.head_sha
                            pre_sync_base = base_sha
                            synced_persisted = False
                            rollback_done = False
                            try:
                                effective_base = new_base or base_sha
                                if wt_path and (wt_path / ".git").exists():
                                    resolved_mb = resolve_merge_base(
                                        self.cfg, wt_path, effective_base, new_sha, default_branch=project.default_branch
                                    )
                                    if resolved_mb:
                                        effective_base = resolved_mb
                                if effective_base:
                                    base_sha = effective_base
                                rebased_test = run_project_tests(self.cfg, project, wt_path)
                                rebased_round = max(task.dev_round, task.rework_count + 1)
                                rebased_test_entry = self._record_test_run(
                                    task_id, project, rebased_test, round_num=rebased_round, stage="RELEASING"
                                )
                                last_test_passed = rebased_test.passed
                                if not rebased_test.passed:
                                    truncated_rebased_out = (rebased_test.output or rebased_test.summary)[-4000:]
                                    fail_source = "rebase_test_failed" if use_rebase_mode else "merge_test_failed"
                                    rebased_test_review = _build_test_failed_review(
                                        None,
                                        rebased_test.summary,
                                        truncated_rebased_out,
                                        source=fail_source,
                                        preserve_existing_blocking=False,
                                    )
                                    rebased_test_review["summary"] = (
                                        f"合并队列自动{sync_verb}最新 {project.default_branch} 后独立测试未通过：{rebased_test.summary}"
                                    )
                                    rebased_test_review["blocking_issues"] = [
                                        f"自动{sync_verb}最新 {project.default_branch} 后独立测试未通过：{rebased_test.summary}"
                                    ]
                                    task = self.store.update_task(
                                        task_id,
                                        head_sha=new_sha,
                                        base_sha=base_sha or task.base_sha,
                                        last_review_json=json.dumps(rebased_test_review, ensure_ascii=False),
                                    )
                                    synced_persisted = True
                                    self.store.log_event(
                                        task_id,
                                        "RELEASING",
                                        "test_failed",
                                        f"{'rebased' if use_rebase_mode else 'merged_default'} ({new_sha[:8]}) {rebased_test.summary}",
                                        {
                                            "tests": rebased_test.summary,
                                            "output": truncated_rebased_out,
                                            "test_run": rebased_test_entry,
                                        },
                                    )
                                    self._pause_for_user(
                                        task_id,
                                        "DEVELOPING",
                                        "release",
                                        f"🛑 合并队列自动{sync_verb}最新 `{project.default_branch}` 后测试未通过（未推送更新 PR），已阻止合并。\n"
                                        f"实测摘要：{rebased_test.summary}\n"
                                        f"失败输出：\n{truncated_rebased_out}",
                                    )
                                    return self.store.get_task(task_id)  # type: ignore[return-value]
                                try:
                                    with self._mirror_lock(project.id):
                                        push_worktree_branch(self.cfg, wt_path, task.branch_name)
                                except Exception as exc:
                                    base_sha = pre_sync_base
                                    rolled_back = self._rollback_unpushed_sync(
                                        task_id,
                                        wt_path,
                                        pre_sync_sha,
                                        reason=f"推送更新 PR 分支失败：{exc}",
                                    )
                                    rollback_done = True
                                    rollback_note = (
                                        "（已回滚本地工作区至同步前提交，可直接回复 `retry` 重试）"
                                        if rolled_back
                                        else ""
                                    )
                                    self._pause_for_user(
                                        task_id,
                                        "RELEASING",
                                        "release",
                                        f"🛑 自动{sync_verb}主干并复测通过，但推送更新 PR 分支失败{rollback_note}：{exc}",
                                    )
                                    return self.store.get_task(task_id)  # type: ignore[return-value]
                                sync_update_kwargs: dict[str, Any] = {
                                    "head_sha": new_sha,
                                    "base_sha": base_sha or task.base_sha,
                                }
                                if (
                                    isinstance(task.last_review, dict)
                                    and str(task.last_review.get("source") or "").strip()
                                    in (_CONFLICT_REVIEW_SOURCES | _MERGE_TEST_FAILED_SOURCES)
                                ):
                                    sync_update_kwargs["last_review_json"] = None
                                task = self.store.update_task(task_id, **sync_update_kwargs)
                                synced_persisted = True
                            except BaseException:
                                if not synced_persisted and not rollback_done:
                                    base_sha = pre_sync_base
                                    self._rollback_unpushed_sync(
                                        task_id,
                                        wt_path,
                                        pre_sync_sha,
                                        reason="主干同步后未完成持久化异常中止",
                                    )
                                raise
                            if wt_path and (wt_path / ".git").exists() and base_sha:
                                last_diff_text = get_diff_between(self.cfg, wt_path, base_sha, new_sha)
                            self.store.log_event(
                                task_id,
                                "RELEASING",
                                "rebased" if use_rebase_mode else "merged_default",
                                f"{sync_verb} {project.default_branch} ({new_sha[:8]}), tests={rebased_test.summary}",
                                {"test_run": rebased_test_entry},
                            )
                            self._post_notification(
                                role="release",
                                parent_message_id=task.root_message_id,
                                text=(
                                    f"🔄 合并队列已自动{sync_verb}最新 `{project.default_branch}`（`{new_sha[:8]}`）"
                                    f"并复测通过：{rebased_test.summary}"
                                ),
                                dedup_key=f"synced-default-{new_sha[:8]}",
                                verbose_only=True,
                            )

                    if rel_role.mode == "read_only":
                        self.store.log_event(
                            task_id,
                            "RELEASING",
                            "bot_mode_mismatch",
                            f"发布 Bot `{rel_role.role}` 配置为 read_only，但发布前实测验收需要在隔离 worktree 中写入临时产物（兼容执行，建议改为 workspace_write）",
                            {
                                "role": rel_role.role,
                                "mode": rel_role.mode,
                                "required_access": "workspace_write",
                                "effective_access": "workspace_write",
                            },
                        )
                    release_cwd = wt_path
                    if not last_diff_text and wt_path and (wt_path / ".git").exists() and base_sha and task.head_sha:
                        try:
                            last_diff_text = get_diff_between(self.cfg, wt_path, base_sha, task.head_sha)
                        except Exception:
                            pass
                    try:
                        verify_release_checkout(self.cfg, release_cwd, task.head_sha, task_id, project.id)
                        rel_prompt = build_release_prompt(
                            project=project,
                            plan=plan,
                            audit_result=task.audit_review or task.last_review or {},
                            head_sha=task.head_sha,
                            pr_url=task.pr_url,
                            test_passed=last_test_passed or (start_stage == "RELEASING"),
                            memory_context=self.memory.compose_for("release", task.project_id),
                            bot_name=rel_role.display_name,
                            custom_system_prompt=rel_role.system_prompt,
                            diff_text=last_diff_text,
                            host_capabilities=format_host_capabilities(detect_host_capabilities(self.cfg)),
                            worktree_path=str(release_cwd),
                        )
                        rel_res = self.runner.run_structured(
                            task_id=task_id,
                            stage="release",
                            role_cfg=rel_role,
                            prompt=rel_prompt,
                            schema=RELEASE_SCHEMA,
                            cwd=release_cwd,
                            read_only=False,
                            on_failover=self._make_failover_notifier(task, "release", "release"),
                            on_heartbeat=self._make_heartbeat_notifier(task, "release", "实测验收与发布"),
                        )
                        dirty_leftovers = verify_and_clean_worktree(self.cfg, release_cwd, task.head_sha, task_id, project.id)
                        if dirty_leftovers:
                            log.warning(
                                "Release acceptance left stray workspace files in %s; cleaned:\n%s",
                                release_cwd,
                                dirty_leftovers[:400],
                            )
                    except CancelledError:
                        return self.store.get_task(task_id)  # type: ignore[return-value]
                    except Exception as exc:
                        self._pause_for_user(task_id, "RELEASING", "release", f"发布实测验收异常：{exc}")
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    rel_status = rel_res.data.get("status")
                    acceptance_checks = [
                        str(item).strip()
                        for item in (rel_res.data.get("acceptance_checks") or [])
                        if str(item).strip()
                    ]
                    rel_round = max(task.dev_round, task.rework_count + 1)
                    rel_blocking = [
                        str(item).strip()
                        for item in (rel_res.data.get("blocking_issues") or [])
                        if str(item).strip()
                    ]
                    rel_review_record: dict[str, Any] = {
                        "status": str(rel_status or "unknown"),
                        "final_verdict": str(rel_status or "unknown"),
                        "model_verdict": str(rel_status or "unknown"),
                        "stage": "RELEASING",
                        "source": "release_acceptance",
                        "round": rel_round,
                        "project_kind": str(rel_res.data.get("project_kind") or ""),
                        "summary": str(
                            rel_res.data.get("risk_check")
                            or rel_res.data.get("release_note")
                            or rel_res.data.get("question")
                            or ""
                        ),
                        "release_note": str(rel_res.data.get("release_note") or ""),
                        "blocking_issues": rel_blocking,
                        "acceptance_checks": acceptance_checks,
                        "non_blocking_notes": [],
                        "question": str(rel_res.data.get("question") or ""),
                        "cli": str(getattr(rel_res, "cli", "") or ""),
                        "model": str(getattr(rel_res, "model", "") or ""),
                        "effort": str(getattr(rel_res, "effort", "") or ""),
                        "duration_sec": getattr(rel_res, "duration_sec", 0.0),
                    }
                    if rel_status == "ok" and "acceptance_checks" in rel_res.data and not acceptance_checks:
                        rel_review_record["status"] = "blocked"
                        rel_review_record["final_verdict"] = "blocked"
                        rel_review_record["override_reason"] = (
                            "未提供实测验收执行证据（acceptance_checks 为空），编排器护栏已拦截"
                        )
                        rel_review_record["summary"] = (
                            "发布前实测验收未提供任何执行证据（acceptance_checks 为空），已阻止盲目合并。"
                        )
                        rel_update_kwargs: dict[str, Any] = {
                            "release_review_json": json.dumps(rel_review_record, ensure_ascii=False),
                        }
                        if (
                            isinstance(task.last_review, dict)
                            and str(task.last_review.get("source") or "").strip()
                            in (_CONFLICT_REVIEW_SOURCES | _MERGE_TEST_FAILED_SOURCES)
                        ):
                            rel_update_kwargs["last_review_json"] = None
                        self.store.update_task(task_id, **rel_update_kwargs)
                        self._pause_for_user(
                            task_id,
                            "RELEASING",
                            "release",
                            "🛑 发布前实测验收未提供任何执行证据（`acceptance_checks` 为空），已阻止盲目合并。",
                        )
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    if rel_status == "changes_requested":
                        blocking_issues = rel_blocking or [
                            str(rel_res.data.get("risk_check") or rel_res.data.get("question") or "发布前实测验收未通过")
                        ]
                        issues_md = "\n".join(f"  - {i}" for i in blocking_issues)
                        acceptance_feedback = {
                            **rel_review_record,
                            "status": "changes_requested",
                            "final_verdict": "changes_requested",
                            "summary": str(rel_res.data.get("risk_check") or "发布前实测验收未通过"),
                            "blocking_issues": blocking_issues,
                        }
                        rel_feedback_json = json.dumps(acceptance_feedback, ensure_ascii=False)
                        self.store.update_task(
                            task_id,
                            release_review_json=rel_feedback_json,
                            last_review_json=rel_feedback_json,
                        )
                        rel_reject_payload = dict(rel_res.data)
                        rel_reject_payload["_meta"] = _result_meta(rel_res)
                        self.store.log_event(
                            task_id,
                            "RELEASING",
                            "changes_requested",
                            acceptance_feedback["summary"],
                            rel_reject_payload,
                        )
                        if task.rework_count >= self.cfg.pipeline.max_rework:
                            self._pause_for_user(
                                task_id,
                                "DEVELOPING",
                                "release",
                                f"🛑 发布前实测验收未通过且已达最大返工上限（{self.cfg.pipeline.max_rework} 轮），已阻止合并。\n"
                                f"PR：{task.pr_url}\n"
                                f"实测阻塞项：\n{issues_md}",
                            )
                            return self.store.get_task(task_id)  # type: ignore[return-value]
                        new_rework = task.rework_count + 1
                        self.store.update_task(task_id, rework_count=new_rework)
                        self._post_notification(
                            role="release",
                            parent_message_id=task.root_message_id,
                            text=(
                                f"🧪 发布前实测验收未通过（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工 · "
                                f"`{rel_res.model}` / `{rel_res.effort}`, {rel_res.duration_sec}s）\n"
                                f"- 阻塞项：\n{issues_md}\n"
                                "退回开发 Bot 修复。"
                            ),
                            dedup_key=f"release-reject-{new_rework}-{(task.head_sha or '')[:8]}",
                            verbose_only=True,
                        )
                        stage = "DEVELOPING"
                        bounce_to_dev = True
                        continue

                    rel_done_kwargs: dict[str, Any] = {
                        "release_review_json": json.dumps(rel_review_record, ensure_ascii=False),
                    }
                    if (
                        isinstance(task.last_review, dict)
                        and str(task.last_review.get("source") or "").strip()
                        in (_CONFLICT_REVIEW_SOURCES | _MERGE_TEST_FAILED_SOURCES)
                    ):
                        rel_done_kwargs["last_review_json"] = None
                    self.store.update_task(task_id, **rel_done_kwargs)
                    if rel_status != "ok":
                        q = rel_res.data.get("question") or rel_res.data.get("risk_check") or "发布核验未通过。"
                        self._pause_for_user(task_id, "RELEASING", "release", q)
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    try:
                        self.registry.set_activity(task_id, stage="release", step_label="merge", activity="锁定 SHA 合并 PR")
                        with self._mirror_lock(project.id):
                            merged_sha = merge_pr_locked(self.cfg, project, task.pr_number, task.head_sha)
                    except MergeShaUnverifiedError as exc:
                        self._pause_for_user(
                            task_id,
                            "RELEASING",
                            "release",
                            f"PR 已合并但未能确认合并提交（已暂停且未写入 merged_sha）：{exc}。请核实后回复 `retry` 重新解析合并提交。",
                        )
                        return self.store.get_task(task_id)  # type: ignore[return-value]
                    except Exception as exc:
                        self._pause_for_user(task_id, "RELEASING", "release", f"合并或部署失败：{exc}")
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    with self._mirror_lock(project.id):
                        remove_worktree(self.cfg, project, wt_path)
                    release_plan = resolve_effective_release_plan(project, task.plan)
                    task = self.store.update_task(
                        task_id,
                        worktree_path=None,
                        head_sha=merged_sha,
                        merged_sha=merged_sha,
                    )
                    post_merge_ctx = (merged_sha, release_plan, rel_res, acceptance_checks)
                finally:
                    merge_lock.release()

                if bounce_to_dev or post_merge_ctx is None:
                    continue
                # Code is merged and merged_sha is persisted -> immediately release dev slot for next queued task
                # before any manual release wait or long-running post-merge workflow poll.
                self.drain_dev_queue(project.id)
                merged_sha, release_plan, rel_res, acceptance_checks = post_merge_ctx
                return self._handle_post_merge_transition(
                    task_id,
                    project,
                    merged_sha,
                    release_plan,
                    rel_res=rel_res,
                    acceptance_checks=acceptance_checks,
                )

        return self.store.get_task(task_id)  # type: ignore[return-value]

    def _format_acceptance_checks_line(self, checks: list[str]) -> str:
        if not checks:
            return ""
        if getattr(self.cfg.feishu, "notify_mode", "concise") != "verbose":
            return f"\n- 实测验收：已通过 {len(checks)} 项独立实测验收"
        return f"\n- 实测验收：{'；'.join(checks[:3])}"

    def _handle_post_merge_transition(
        self,
        task_id: str,
        project: ProjectConfig,
        merged_sha: str,
        release_plan: dict[str, Any],
        *,
        rel_res: Any = None,
        acceptance_checks: list[str] | None = None,
    ) -> Task:
        """Route post-merge execution AFTER merge_lock has been released."""
        trigger = str(release_plan.get("trigger") or "after_merge").strip().lower()
        recipe_name = str(release_plan.get("recipe") or "").strip()
        checks = list(acceptance_checks or [])
        checks_line = self._format_acceptance_checks_line(checks)
        rel_note = str(rel_res.data.get("release_note") or "") if rel_res is not None else ""

        if trigger == "none":
            deploy_summary = f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，本次按发布计划跳过发布。"
            rel_result = {
                "ok": True,
                "driver": "none",
                "recipe": recipe_name,
                "trigger": "none",
                "params": {},
                "merged_sha": merged_sha,
                "summary": deploy_summary,
            }
            task = self.store.update_task(
                task_id,
                status="DONE",
                paused_stage=None,
                worktree_path=None,
                head_sha=merged_sha,
                merged_sha=merged_sha,
                release_status="skipped",
                release_result_json=json.dumps(rel_result, ensure_ascii=False),
                error_message=None,
            )
            event_payload: dict[str, Any] = dict(rel_res.data) if rel_res is not None else {}
            if rel_res is not None:
                event_payload["_meta"] = _result_meta(rel_res)
            event_payload["release_plan"] = release_plan
            event_payload["release_result"] = rel_result
            self.store.log_event(task_id, "RELEASING", "done", deploy_summary, event_payload)
            self._log_tier_outcome(task_id, "DONE")
            self._post_notification(
                role="release",
                parent_message_id=task.root_message_id,
                text=(
                    f"🚀 合并完成（跳过发布 · `{task_id}` · `{project.id}`）\n"
                    f"- PR：{task.pr_url}\n"
                    f"- 说明：{rel_note}{checks_line}\n"
                    f"- 结果：{deploy_summary}"
                ),
                dedup_key=f"release-done-{merged_sha[:8]}",
                fallback_url=task_web_url(self.cfg, task_id, "events"),
            )
            self.notify_issue_lifecycle(
                task,
                "done",
                detail=rel_note or deploy_summary,
                pr_url=task.pr_url,
                dedup_key=f"done-{task_id}",
            )
            return task

        if trigger == "manual":
            task = self.store.update_task(
                task_id,
                status="AWAITING_RELEASE",
                paused_stage=None,
                worktree_path=None,
                head_sha=merged_sha,
                merged_sha=merged_sha,
                release_status="awaiting",
                error_message=None,
            )
            event_payload = dict(rel_res.data) if rel_res is not None else {}
            if rel_res is not None:
                event_payload["_meta"] = _result_meta(rel_res)
            event_payload["release_plan"] = release_plan
            event_payload["merged_sha"] = merged_sha
            self.store.log_event(
                task_id,
                "RELEASING",
                "awaiting_release",
                f"代码已合入 {project.default_branch} ({merged_sha[:8]})，等待人工确认执行发布 ({recipe_name})",
                event_payload,
            )
            plan_brief = format_release_plan_markdown(project, release_plan, brief=True)
            self._post_notification(
                role="release",
                parent_message_id=task.root_message_id,
                text=(
                    f"📦 代码已合并，等待人工确认发布 (`{task_id}` · `{project.id}`)\n"
                    f"- PR：{task.pr_url}\n"
                    f"- Commit：`{merged_sha[:8]}`{checks_line}"
                    f"{plan_brief}\n\n"
                    "👉 请在当前话题回复 `release` 执行发布（或在 Web 控制台点击「执行发布」），"
                    "或回复 `跳过发布` 直接归档。"
                ),
                dedup_key=f"awaiting-release-{merged_sha[:8]}",
                mention_owner=True,
                fallback_url=task_web_url(self.cfg, task_id, "plan"),
            )
            self.notify_issue_lifecycle(
                task,
                "awaiting_release",
                detail=f"方案 `{recipe_name}`，参数 `{json.dumps(release_plan.get('params') or {}, ensure_ascii=False)}`",
                pr_url=task.pr_url,
                dedup_key=f"awaiting-release-{task_id}-{merged_sha[:8]}",
            )
            return task

        # trigger == "after_merge"
        rel_status_tag = "legacy_running" if not project.has_explicit_release else "running"
        self.store.update_task(task_id, status="RELEASING", release_status=rel_status_tag)
        return self._execute_post_merge_release(
            task_id,
            project,
            merged_sha,
            release_plan,
            rel_res=rel_res,
            acceptance_checks=checks,
        )

    def claim_post_merge_release(
        self,
        task_id: str,
        *,
        allow_legacy_needs_user: bool = False,
    ) -> Task | None:
        """Atomically claim a merged task for post-merge release."""
        task = self.store.get_task(task_id)
        if task is None:
            return None
        project = self.cfg.projects.get(task.project_id or "") if task.project_id else None
        if project is None:
            return None
        rel_status_tag = "legacy_running" if not project.has_explicit_release else "running"
        return self.store.claim_task_release(
            task_id,
            allow_legacy_needs_user=allow_legacy_needs_user,
            release_status=rel_status_tag,
        )

    def execute_claimed_release(
        self,
        task_id: str,
        claimed: Task,
        *,
        trigger_id: str = "",
    ) -> Task | None:
        """Execute post-merge release for an already CAS-claimed task."""
        project = self.cfg.projects.get(claimed.project_id or "") if claimed.project_id else None
        if project is None:
            return self.store.get_task(task_id)
        merged_sha = str(claimed.merged_sha or claimed.head_sha or "").strip()
        if not merged_sha:
            err = "缺少已合并的 Commit SHA（merged_sha），无法执行发布。"
            updated = self.store.update_task(
                task_id,
                status="RELEASE_FAILED",
                release_status="failed",
                error_message=err,
            )
            self.store.log_event(task_id, "RELEASING", "release_failed", err)
            return updated

        release_plan = resolve_effective_release_plan(project, claimed.plan)
        recipe_name = str(release_plan.get("recipe") or "")
        self._post_notification(
            role="release",
            parent_message_id=claimed.root_message_id,
            text=f"🚀 `{task_id}` 开始执行发布（方案：`{recipe_name}` · Commit `{merged_sha[:8]}`）...",
            dedup_key=f"release-start-{trigger_id or claimed.updated_at}",
        )
        try:
            return self._execute_post_merge_release(
                task_id,
                project,
                merged_sha,
                release_plan,
            )
        finally:
            self.registry.clear_activity(task_id)

    def run_post_merge_release(
        self,
        task_id: str,
        *,
        trigger_msg_id: str = "",
        allow_legacy_needs_user: bool = False,
    ) -> Task | None:
        """Atomically claim and execute post-merge release for AWAITING_RELEASE or RELEASE_FAILED tasks."""
        task = self.store.get_task(task_id)
        if task is None:
            return None
        project = self.cfg.projects.get(task.project_id or "") if task.project_id else None
        if project is None:
            return task
        claimed = self.claim_post_merge_release(
            task_id,
            allow_legacy_needs_user=allow_legacy_needs_user,
        )
        if claimed is None:
            self._post_notification(
                role="release",
                parent_message_id=task.root_message_id,
                text=f"`{task_id}` 发布正在执行中或当前状态不可触发发布，已忽略重复请求。",
                dedup_key=f"release-busy-{trigger_msg_id or task_id}",
            )
            return self.store.get_task(task_id)
        return self.execute_claimed_release(task_id, claimed, trigger_id=trigger_msg_id)

    def skip_post_merge_release(self, task_id: str, *, reason: str = "跳过发布") -> Task | None:
        """Atomically archive an AWAITING_RELEASE / RELEASE_FAILED / legacy post-merge task as DONE without releasing."""
        task = self.store.get_task(task_id)
        if task is None:
            return None
        merged_sha = str(task.merged_sha or task.head_sha or "")
        rel_result = {
            "ok": True,
            "driver": "none",
            "skipped": True,
            "merged_sha": merged_sha,
            "summary": f"代码已合并（`{merged_sha[:8]}`），{reason}。",
        }
        updated = self.store.skip_release_if_pending(
            task_id,
            json.dumps(rel_result, ensure_ascii=False),
            reason=reason,
        )
        if updated is None:
            return None
        self.store.log_event(task_id, "RELEASING", "release_skipped", rel_result["summary"], {"release_result": rel_result})
        self._log_tier_outcome(task_id, "DONE")
        self._post_notification(
            role="release",
            parent_message_id=updated.root_message_id,
            text=f"✅ `{task_id}` 已跳过发布并归档为完成（代码保留已合并状态 `{merged_sha[:8]}`）。",
            dedup_key=f"release-skip-{task_id}-{updated.updated_at}",
        )
        self.notify_issue_lifecycle(
            updated,
            "done",
            detail=rel_result["summary"],
            pr_url=updated.pr_url,
            dedup_key=f"done-{task_id}",
        )
        return updated

    def _execute_post_merge_release(
        self,
        task_id: str,
        project: ProjectConfig,
        merged_sha: str,
        release_plan: dict[str, Any],
        *,
        rel_res: Any = None,
        acceptance_checks: list[str] | None = None,
    ) -> Task:
        """Execute post-merge release under per-project _release_lock (separate from _merge_lock)."""
        recipe_name = str(release_plan.get("recipe") or "").strip()
        params = dict(release_plan.get("params") or {})
        checks = list(acceptance_checks or [])
        checks_line = self._format_acceptance_checks_line(checks)
        rel_note = str(rel_res.data.get("release_note") or "") if rel_res is not None else ""

        with self._release_lock(project.id):
            self.registry.set_activity(
                task_id,
                stage="release",
                step_label="post-merge-release",
                activity=f"执行发布 ({recipe_name or 'default'})",
            )
            should_schedule_reload = False
            reload_deploy_cfg: dict[str, Any] | None = None
            reload_recipe_name: str | None = None
            rel_result: dict[str, Any]
            deploy_summary = ""

            try:
                if not project.has_explicit_release and recipe_name in {"", "legacy"}:
                    # Legacy deploy mode: preserve exact 4-positional-argument call contract for all existing mocks
                    deploy_summary = run_post_merge_deploy(
                        self.cfg, project, self.cfg.repos_dir / project.id, merged_sha
                    )
                    rel_result = {
                        "ok": True,
                        "driver": str((project.deploy or {}).get("type", "none")),
                        "recipe": "legacy",
                        "params": {},
                        "merged_sha": merged_sha,
                        "summary": deploy_summary,
                    }
                    should_schedule_reload = True
                else:
                    rel_cfg = get_project_release_config(project)
                    recipe_obj = rel_cfg.get_recipe(recipe_name)
                    if recipe_obj is None:
                        raise ReleaseExecutionError(
                            f"项目 `{project.id}` 未找到已登记的发布方案 `{recipe_name}`",
                            {"ok": False, "recipe": recipe_name, "merged_sha": merged_sha},
                        )
                    if recipe_obj.type == "none":
                        deploy_summary = (
                            f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，"
                            f"方案 `{recipe_name}` 仅合并代码，无需额外发布。"
                        )
                        rel_result = {
                            "ok": True,
                            "driver": "none",
                            "recipe": recipe_name,
                            "params": params,
                            "merged_sha": merged_sha,
                            "summary": deploy_summary,
                        }
                        should_schedule_reload = False
                    elif recipe_obj.type == "github_workflow":
                        rel_result = run_github_workflow_release(
                            self.cfg,
                            project,
                            recipe_obj.raw,
                            merged_sha,
                            params=params,
                            recipe_name=recipe_name,
                        )
                        deploy_summary = str(rel_result.get("summary") or "")
                        if recipe_obj.raw.get("health_checks") and not recipe_obj.raw.get("reload_when_idle_cmd"):
                            hc_summary = run_post_deploy_checks(
                                self.cfg,
                                project,
                                self.cfg.repos_dir / project.id,
                                merged_sha,
                                deploy_cfg=recipe_obj.raw,
                                params=params,
                            )
                            if hc_summary:
                                deploy_summary = f"{deploy_summary} {hc_summary}"
                                rel_result["summary"] = deploy_summary
                        if recipe_obj.raw.get("reload_when_idle_cmd"):
                            should_schedule_reload = True
                            reload_deploy_cfg = recipe_obj.raw
                            reload_recipe_name = recipe_name
                    else:
                        deploy_summary = run_post_merge_deploy(
                            self.cfg,
                            project,
                            self.cfg.repos_dir / project.id,
                            merged_sha,
                            recipe=recipe_obj.raw,
                            params=params,
                        )
                        rel_result = {
                            "ok": True,
                            "driver": recipe_obj.type,
                            "recipe": recipe_name,
                            "params": params,
                            "merged_sha": merged_sha,
                            "summary": deploy_summary,
                        }
                        if recipe_obj.raw.get("reload_when_idle_cmd"):
                            should_schedule_reload = True
                            reload_deploy_cfg = recipe_obj.raw
                            reload_recipe_name = recipe_name
            except Exception as exc:
                err_msg = str(exc)
                err_result = (
                    dict(exc.result)
                    if isinstance(exc, ReleaseExecutionError)
                    else {
                        "ok": False,
                        "recipe": recipe_name,
                        "params": params,
                        "merged_sha": merged_sha,
                        "error": err_msg,
                    }
                )
                err_result.setdefault("ok", False)
                err_result.setdefault("recipe", recipe_name)
                err_result.setdefault("merged_sha", merged_sha)
                err_result.setdefault("error", err_msg)

                if not project.has_explicit_release:
                    self.store.update_task(
                        task_id,
                        release_status="failed",
                        release_result_json=json.dumps(err_result, ensure_ascii=False),
                    )
                    self._pause_for_user(task_id, "RELEASING", "release", f"合并或部署失败：{err_msg}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                task = self.store.update_task(
                    task_id,
                    status="RELEASE_FAILED",
                    paused_stage=None,
                    release_status="failed",
                    release_result_json=json.dumps(err_result, ensure_ascii=False),
                    error_message=err_msg,
                )
                self.store.log_event(
                    task_id,
                    "RELEASING",
                    "release_failed",
                    err_msg[:300],
                    {"release_plan": release_plan, "release_result": err_result},
                )
                self._log_tier_outcome(task_id, "RELEASE_FAILED")
                self._post_notification(
                    role="release",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"❌ 发布失败 (`{task_id}` · `{project.id}` · 方案 `{recipe_name}`)\n"
                        f"- 代码已合并至 `{project.default_branch}` (`{merged_sha[:8]}`)，**不会回滚代码**\n"
                        f"- 失败原因：{err_msg}\n\n"
                        "👉 排查修复后可在当前话题回复 `release`（或在控制台点击「重试发布」）原地重试，"
                        "或回复 `跳过发布` 归档。"
                    ),
                    dedup_key=f"release-failed-{task_id}-{task.updated_at}",
                    mention_owner=True,
                    fallback_url=task_web_url(self.cfg, task_id, "events"),
                )
                self.notify_issue_lifecycle(
                    task,
                    "release_failed",
                    detail=err_msg[:400],
                    pr_url=task.pr_url,
                    dedup_key=f"release-failed-{task_id}-{task.updated_at}",
                )
                return task

            task = self.store.update_task(
                task_id,
                status="DONE",
                paused_stage=None,
                worktree_path=None,
                head_sha=merged_sha,
                merged_sha=merged_sha,
                release_status="succeeded",
                release_result_json=json.dumps(rel_result, ensure_ascii=False),
                error_message=None,
            )
            release_payload: dict[str, Any] = dict(rel_res.data) if rel_res is not None else {}
            if rel_res is not None:
                release_payload["_meta"] = _result_meta(rel_res)
            release_payload["release_plan"] = release_plan
            release_payload["release_result"] = rel_result
            self.store.log_event(task_id, "RELEASING", "done", deploy_summary, release_payload)
            self._log_tier_outcome(task_id, "DONE")
            self._post_notification(
                role="release",
                parent_message_id=task.root_message_id,
                text=(
                    f"🚀 发布完成 (`{task_id}` · `{project.id}`)\n"
                    f"- PR：{task.pr_url}\n"
                    f"- 说明：{rel_note}{checks_line}\n"
                    f"- 结果：{deploy_summary}"
                ),
                dedup_key=f"release-done-{merged_sha[:8]}",
                fallback_url=task_web_url(self.cfg, task_id, "events"),
            )
            self.notify_issue_lifecycle(
                task,
                "done",
                detail=rel_note or deploy_summary,
                pr_url=task.pr_url,
                dedup_key=f"done-{task_id}",
            )
            if should_schedule_reload:
                try:
                    if reload_deploy_cfg is None and reload_recipe_name is None:
                        schedule_idle_reload(
                            self.cfg,
                            project,
                            task_id=task_id,
                            root_message_id=task.root_message_id,
                            merged_sha=merged_sha,
                        )
                    else:
                        schedule_idle_reload(
                            self.cfg,
                            project,
                            task_id=task_id,
                            root_message_id=task.root_message_id,
                            merged_sha=merged_sha,
                            deploy_cfg=reload_deploy_cfg,
                            recipe_name=reload_recipe_name,
                            params=params,
                        )
                except Exception:
                    log.exception("Failed to schedule idle reload for %s", task_id)
            return task

    # ------------------------------------------------------------------
    # Message formatters
    # ------------------------------------------------------------------
    def _format_plan_review_section(self, plan: dict[str, Any], *, brief: bool = False) -> str:
        review = plan.get("_review")
        if not isinstance(review, dict):
            return ""
        status = str(review.get("status") or "").strip().lower()
        if status == "skipped":
            reason = str(review.get("reason") or "已跳过").strip()
            prefix = "\n" if brief else "\n\n"
            return f"{prefix}🔍 **交叉复核**：未复核：{reason}"

        model = str(review.get("model") or "unknown")
        effort = str(review.get("effort") or "")
        dur = review.get("duration_sec")
        summary = str(review.get("summary") or "").strip()
        issues = [i for i in (review.get("issues") or []) if isinstance(i, dict)]
        revised = bool(review.get("revised"))
        responses = [str(r).strip() for r in (review.get("responses") or []) if str(r).strip()]
        revise_error = str(review.get("revise_error") or "").strip()

        if status == "approve":
            verdict = "通过 (`approve`)"
        elif revised:
            verdict = "建议修订 → 已修订 1 轮 (`revise`)"
        else:
            verdict = f"建议修订 (`{status or 'revise'}`)"

        meta_parts = [f"`{model}`"]
        if effort:
            meta_parts.append(f"`{effort}`")
        meta = " / ".join(meta_parts)
        if isinstance(dur, (int, float)):
            meta = f"{meta}, {dur:.1f}s"

        if brief:
            if status == "approve":
                return "\n🔍 **交叉复核**：已通过独立复核"
            if revised:
                adopted = 0
                rejected = 0
                for resp in responses:
                    if "[不采纳]" in resp or "不采纳" in resp or "未采纳" in resp:
                        rejected += 1
                    elif "[采纳]" in resp or "采纳" in resp:
                        adopted += 1
                if adopted or rejected:
                    return f"\n🔍 **交叉复核**：已按独立复核意见完成修订（采纳 {adopted} 条 / 未采纳 {rejected} 条）"
                return "\n🔍 **交叉复核**：已按独立复核意见完成修订"
            if revise_error:
                return "\n🔍 **交叉复核**：独立复核建议修订，自动修订未完成（已保留初版方案供确认）"
            return "\n🔍 **交叉复核**：独立复核建议进一步确认"

        lines = [f"\n\n🔍 **交叉复核**（{meta}）：{verdict}"]
        if summary:
            lines.append(f"- **复核结论**：{summary}")
        if issues:
            lines.append("- **问题清单**：")
            for idx, item in enumerate(issues, 1):
                sev = str(item.get("severity") or "major")
                point = str(item.get("point") or "").strip()
                evidence = str(item.get("evidence") or "").strip()
                suggestion = str(item.get("suggestion") or "").strip()
                detail = f"  {idx}. [{sev}] {point}"
                extras = []
                if evidence:
                    extras.append(f"证据：{evidence}")
                if suggestion:
                    extras.append(f"建议：{suggestion}")
                if extras:
                    detail += f"（{'；'.join(extras)}）"
                lines.append(detail)
        else:
            lines.append("- **问题清单**：无")
        if revised:
            lines.append("- **Supervisor 逐条处理说明**：")
            if responses:
                for resp in responses:
                    lines.append(f"  - {resp}")
            else:
                lines.append("  - 已按复核意见修订方案。")
        if revise_error:
            lines.append(f"- **修订异常**：未复核修订（{revise_error}），保留初版方案供人工确认。")
        return "\n".join(lines)

    def _format_tier_line(self, task: Task) -> str:
        if not task.tier:
            return ""
        source = task.tier_source
        label = tier_source_label(source)
        reason = _DEFAULT_TIER_REASON if source == "default" else (task.tier_reason or "").strip()
        if label and reason:
            return f"档位：{task.tier}（{label}）· {reason}\n"
        if label:
            return f"档位：{task.tier}（{label}）\n"
        if reason:
            return f"档位：{task.tier}（{reason}）\n"
        return f"档位：{task.tier}\n"

    def _format_plan_card(
        self,
        task: Task,
        plan: dict[str, Any],
        duration: float,
        model: str,
        effort: str,
        *,
        readonly_warnings: list[str] | None = None,
    ) -> str:
        files = "\n".join(f"  - `{f}`" for f in (plan.get("files_to_change") or [])[:12]) or "  - （由开发按架构定位）"
        steps = "\n".join(f"  {idx}. {s}" for idx, s in enumerate(plan.get("implementation_steps") or [], 1))
        criteria = "\n".join(f"  - {c}" for c in (plan.get("acceptance_criteria") or []))
        risks = plan.get("risks") or []
        risk_block = ("\n⚠️ **风险点**：\n" + "\n".join(f"  - {r}" for r in risks)) if risks else ""
        review_block = self._format_plan_review_section(plan, brief=False)
        ro_block = ("\n\n" + "\n".join(readonly_warnings)) if readonly_warnings else ""
        proj_for_card = self.cfg.projects.get(task.project_id or "") if task.project_id else None
        release_block = format_release_plan_markdown(proj_for_card, plan.get("release_plan"), brief=False)
        need_approval = bool(
            self.cfg.pipeline.require_plan_approval
            or (task.issue_number is not None and proj_for_card and proj_for_card.github_issues.require_approval)
        )
        footer = (
            "\n\n👉 **请确认**：在本话题回复 `go`（或 `@supervisor go`）开始自动开发→审核→合并发布；"
            "直接回复修改意见可重出 Plan；回复 `cancel` 取消。"
            if need_approval
            else ""
        )
        tier_line = self._format_tier_line(task)
        user_brief = str(plan.get("user_brief") or "").strip()
        user_brief_block = f"\n💡 **方案说明（通俗版）**：\n{user_brief}\n" if user_brief else ""
        return (
            f"📋 **方案已就绪** `{task.id}` · 项目：`{task.project_id}`（`{model}` / `{effort}`, {duration}s）\n"
            f"{tier_line}"
            f"**标题**：{plan.get('title', '')}\n"
            f"{user_brief_block}"
            f"**摘要**：{plan.get('summary', '')}\n\n"
            f"🏗 **架构说明**：{plan.get('architecture_notes', '')}\n\n"
            f"📁 **预计改动文件**：\n{files}\n\n"
            f"📝 **实施步骤**：\n{steps}\n\n"
            f"🎯 **验收标准**：\n{criteria}{risk_block}{release_block}{review_block}{ro_block}{footer}"
        )

    def _format_plan_card_brief(
        self,
        task: Task,
        plan: dict[str, Any],
        duration: float,
        model: str,
        effort: str,
        *,
        readonly_warnings: list[str] | None = None,
    ) -> str:
        """Safe Feishu overview with a Web Console deep link."""
        title = str(plan.get("title", "")).strip()
        user_brief = str(plan.get("user_brief") or "").strip()
        summary = str(plan.get("summary") or "").strip()
        n_files = len(plan.get("files_to_change") or [])
        n_steps = len(plan.get("implementation_steps") or [])
        n_criteria = len(plan.get("acceptance_criteria") or [])
        plan_url = task_web_url(self.cfg, task.id, "plan")
        review_block = self._format_plan_review_section(plan, brief=True)
        ro_block = ("\n" + "\n".join(readonly_warnings)) if readonly_warnings else ""
        tier_line = self._format_tier_line(task)
        proj_for_brief = self.cfg.projects.get(task.project_id or "") if task.project_id else None
        release_block = format_release_plan_markdown(proj_for_brief, plan.get("release_plan"), brief=True)
        need_approval = bool(
            self.cfg.pipeline.require_plan_approval
            or (task.issue_number is not None and proj_for_brief and proj_for_brief.github_issues.require_approval)
        )
        footer = (
            "👉 回复 `go` 开始自动开发→审核→合并发布；直接回复修改意见可修订方案；回复 `cancel` 取消。"
            if need_approval
            else ""
        )
        header = (
            f"📋 **方案已就绪** `{task.id}` · 项目：`{task.project_id}`（`{model}` / `{effort}`, {duration:.1f}s）\n"
            f"{tier_line}"
            f"**标题**：{title}\n"
        )
        tail = (
            f"{release_block}{review_block}{ro_block}\n"
            f"🔗 **查看完整方案**：[点击在 Web 控制台查看完整 Plan]({plan_url})\n"
            f"本地文件：`logs/{task.id}/plan.md`\n\n"
            f"{footer}"
        )
        budget = max(120, min(1200, 1900 - len(header) - len(tail)))
        if user_brief:
            brief_body = (
                user_brief[: budget - 1].rstrip() + "…"
                if len(user_brief) > budget
                else user_brief
            )
            content_block = f"💡 **方案说明**：\n{brief_body}"
        else:
            overview = f"**概览**：预计改动 {n_files} 个文件、{n_steps} 个实施步骤、{n_criteria} 项验收标准"
            if summary:
                summary_budget = max(60, budget - len(overview) - 12)
                summary_text = (
                    summary[: summary_budget - 1].rstrip() + "…"
                    if len(summary) > summary_budget
                    else summary
                )
                content_block = f"**摘要**：{summary_text}\n{overview}"
            else:
                content_block = overview
        return f"{header}{content_block}{tail}"

    def _format_task_brief(self, t: Task) -> str:
        tier_part = f" [档位：{t.tier}]" if t.tier else ""
        pr_part = f" | PR: {t.pr_url}" if t.pr_url else ""
        q_part = f"\n  待确认：{t.last_question[:120]}" if t.status == "NEEDS_USER" and t.last_question else ""
        if t.status == "QUEUED":
            status_label = "QUEUED · 排队等待项目开发槽位" if t.is_dev_queued else "QUEUED · 排队等待规划槽位"
        else:
            status_label = t.status
        return f"- `{t.id}` [{status_label}]{tier_part} `{t.project_id or '?'}` · {t.request_text[:50]}{pr_part}{q_part}"

    def _reply_status(self, parent_message_id: str) -> None:
        tasks = self.store.list_tasks(limit=8)
        body = "\n".join(self._format_task_brief(t) for t in tasks) if tasks else "暂无历史任务。"
        self._post_notification(
            role="supervisor",
            parent_message_id=parent_message_id,
            text=f"📊 **DevFlow 最近任务**\n{body}",
            dedup_key=f"list-{parent_message_id}",
        )

    def _reply_help(self, parent_message_id: str) -> None:
        self._post_notification(
            role="supervisor",
            parent_message_id=parent_message_id,
            text=(
                "🤖 **DevFlow 使用指南**\n"
                "- 提需求：群里 `@supervisor <项目名+需求>`（可加 `#heavy` 升档或 `#fast` 降档）\n"
                "- 确认开工：在方案话题里回复 `go`（或直接写修改意见让总指挥修订 Plan）\n"
                "- 急停任务：在任务话题里随时回复 `stop` / `cancel`\n"
                "- 查进度：群里 `@supervisor status`"
            ),
            dedup_key=f"help-{parent_message_id}",
        )
