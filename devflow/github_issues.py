"""GitHub Issues polling, filtering, and task synchronization via `gh` CLI."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .config import AppConfig, DEFAULT_ISSUE_PLAN_CONCURRENCY, ProjectConfig
from .release import extract_release_instruction
from .runners import build_subprocess_env

log = logging.getLogger("devflow.github_issues")

_ISSUE_JSON_FIELDS = "number,title,body,labels,author,url,state,createdAt,updatedAt"
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_PRIVATE_URL_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
    r"(?::\d+)?(?:/[^\s)\"'>]*)?",
    re.IGNORECASE,
)
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d+)?\b"
)
_LOCAL_PATH_RE = re.compile(
    r"(?:/Users/[^/\s\"'`<>]+(?:/[^\s\"'`<>]*)?|"
    r"/home/[^/\s\"'`<>]+(?:/[^\s\"'`<>]*)?|"
    r"/private/(?:var|tmp)/[^\s\"'`<>]+|"
    r"[A-Za-z]:\\[^\s\"'`<>]+)"
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:ghp_[A-Za-z0-9_]+|gho_[A-Za-z0-9_]+|ghu_[A-Za-z0-9_]+|ghs_[A-Za-z0-9_]+|"
    r"github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)
_SECRET_KV_RE = re.compile(
    r"\b(token|secret|password|passwd|api[_-]?key|access[_-]?key)\s*([:=])\s*([^\s,;\"'`]+)",
    re.IGNORECASE,
)


class IssueResyncConflictError(RuntimeError):
    """Raised when an issue already has an active, paused, or DONE task and cannot be resynced."""


class IssueResyncRejectedError(ValueError):
    """Raised when an issue cannot be resynced due to state/filter/config rules."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_open_issues(cfg: AppConfig, project: ProjectConfig, *, limit: int = 50) -> list[dict[str, Any]]:
    """Fetch open GitHub Issues for a project using the host's authenticated `gh` CLI."""
    cmd = [
        "gh",
        "issue",
        "list",
        "--repo",
        project.repository,
        "--state",
        "open",
        "--limit",
        str(max(1, int(limit))),
        "--json",
        _ISSUE_JSON_FIELDS,
    ]
    proc = subprocess.run(
        cmd,
        env=build_subprocess_env(cfg),
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"gh exited with {proc.returncode}").strip()
        raise RuntimeError(f"gh issue list failed for {project.repository}: {err[:400]}")
    raw = (proc.stdout or "").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected gh issue list output for {project.repository}")
    return [item for item in data if isinstance(item, dict)]


def fetch_issue(cfg: AppConfig, project: ProjectConfig, issue_number: int) -> dict[str, Any]:
    """Fetch a single GitHub Issue by number using `gh issue view`."""
    num = int(issue_number)
    if num <= 0:
        raise IssueResyncRejectedError("invalid issue_number")
    cmd = [
        "gh",
        "issue",
        "view",
        str(num),
        "--repo",
        project.repository,
        "--json",
        _ISSUE_JSON_FIELDS,
    ]
    proc = subprocess.run(
        cmd,
        env=build_subprocess_env(cfg),
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"gh exited with {proc.returncode}").strip()
        raise RuntimeError(f"gh issue view failed for {project.repository}#{num}: {err[:400]}")
    raw = (proc.stdout or "").strip()
    if not raw:
        raise RuntimeError(f"Empty gh issue view output for {project.repository}#{num}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected gh issue view output for {project.repository}#{num}")
    return data


def _exec_gh_issue_comment(
    cfg: AppConfig,
    repository: str,
    issue_number: int,
    body: str,
    *,
    timeout: int = 20,
) -> None:
    """Low-level `gh issue comment` wrapper (intercepted in tests/conftest.py by default)."""
    cmd = [
        "gh",
        "issue",
        "comment",
        str(int(issue_number)),
        "--repo",
        repository,
        "--body-file",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        input=body,
        env=build_subprocess_env(cfg),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"gh exited with {proc.returncode}").strip()
        raise RuntimeError(f"gh issue comment failed for {repository}#{issue_number}: {err[:400]}")


def public_task_url(cfg: AppConfig, task_id: str, sub: str = "plan") -> str | None:
    """Return a clickable console URL ONLY when `cfg.web.public_url` is explicitly configured (never LAN IP)."""
    base = str(getattr(getattr(cfg, "web", None), "public_url", "") or "").strip().rstrip("/")
    if not base or not _HTTP_URL_RE.match(base):
        return None
    if _PRIVATE_URL_RE.match(base):
        return None
    return f"{base}/?task={task_id}&sub={sub}"


def sanitize_issue_comment_text(cfg: AppConfig, text: str | None, *, max_len: int = 420) -> str:
    """Scrub local paths, LAN IPs, and credentials from text before posting to a GitHub Issue."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = raw
    data_dir = getattr(cfg, "data_dir", None)
    if data_dir is not None:
        for variant in {str(data_dir), str(data_dir.resolve())}:
            if variant and variant != "/":
                cleaned = cleaned.replace(variant, "<workspace>")
    cleaned = _SECRET_TOKEN_RE.sub("<redacted>", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2<redacted>", cleaned)
    cleaned = _PRIVATE_URL_RE.sub("<redacted-lan>", cleaned)
    cleaned = _PRIVATE_IP_RE.sub("<redacted-lan>", cleaned)
    cleaned = _LOCAL_PATH_RE.sub("<local-path>", cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def format_issue_lifecycle_comment(
    cfg: AppConfig,
    project: ProjectConfig,
    task,
    event: str,
    *,
    detail: str | None = None,
    matched_by: str | None = None,
    pr_url: str | None = None,
    previous_task_id: str | None = None,
) -> str:
    """Format a concise, sanitized Chinese status comment for a GitHub Issue lifecycle event."""
    task_id = str(getattr(task, "id", "") or "")
    title = sanitize_issue_comment_text(cfg, getattr(task, "display_title", None) or getattr(task, "title", None), max_len=120)
    safe_detail = sanitize_issue_comment_text(cfg, detail, max_len=420)
    link = public_task_url(cfg, task_id, "plan")
    safe_pr = str(pr_url or getattr(task, "pr_url", None) or "").strip()
    if not _HTTP_URL_RE.match(safe_pr):
        safe_pr = ""

    task_status = str(getattr(task, "status", "") or "").strip().upper()
    is_dev_queued = bool(getattr(task, "is_dev_queued", False)) or (
        task_status == "QUEUED"
        and (
            str(getattr(task, "paused_stage", "") or "").strip().upper() == "DEVELOPING"
            or bool(str(getattr(task, "plan_json", "") or "").strip())
        )
    )
    lines: list[str] = []
    if event == "created":
        lines.append(f"🤖 **DevFlow 已接单处理此 Issue**（任务 `{task_id}`）")
        if title:
            lines.append(f"- 标题：{title}")
        if matched_by:
            lines.append(f"- 触发规则：`{matched_by}`")
        if task_status == "QUEUED":
            if is_dev_queued:
                lines.append("- 当前状态：`QUEUED`（已进入项目开发排队队列，等待开发并发槽位）")
            else:
                lines.append("- 当前状态：`QUEUED`（已进入规划队列，等待并发槽位）")
        else:
            lines.append("- 当前状态：`PLANNING`（正在制定实施方案）")
    elif event == "resynced":
        lines.append(f"🔄 **DevFlow 已重新同步此 Issue**（新任务 `{task_id}`）")
        if previous_task_id:
            lines.append(f"- 前序任务：`{previous_task_id}`")
        if title:
            lines.append(f"- 标题：{title}")
        if matched_by:
            lines.append(f"- 触发规则：`{matched_by}`")
        if task_status == "QUEUED":
            if is_dev_queued:
                lines.append("- 当前状态：`QUEUED`（已进入项目开发排队队列，等待开发并发槽位）")
            else:
                lines.append("- 当前状态：`QUEUED`（已进入规划队列，等待并发槽位）")
        else:
            lines.append("- 当前状态：`PLANNING`（已拉取最新 Issue 内容重新规划）")
    elif event == "dev_queued":
        lines.append(f"⏳ **方案已确认，已进入项目开发排队队列**（任务 `{task_id}` · `QUEUED`）")
        if title:
            lines.append(f"- 方案：{title}")
        if safe_detail:
            lines.append(f"- 排队说明：{safe_detail}")
        lines.append("- 下一步：前序任务合入主干或取消释放槽位后，将自动基于最新主干创建工作区开始开发。")
    elif event == "awaiting_go":
        lines.append(f"📋 **实施方案已就绪，等待人工确认**（任务 `{task_id}` · `AWAITING_GO`）")
        if title:
            lines.append(f"- 方案：{title}")
        if safe_detail:
            lines.append(f"- 摘要：{safe_detail}")
        lines.append("- 下一步：请在 DevFlow 控制台或飞书话题确认开工（`go`），或提出修订意见。")
    elif event == "needs_user":
        stage = str(getattr(task, "paused_stage", None) or "").strip()
        stage_part = f" · 阶段 `{stage}`" if stage else ""
        lines.append(f"⏸️ **任务已暂停，等待人工介入**（任务 `{task_id}` · `NEEDS_USER`{stage_part}）")
        if safe_detail:
            lines.append(f"- 原因：{safe_detail}")
        holds_slot = (
            stage.upper() in {"DEVELOPING", "AUDITING", "RELEASING"}
            and not str(getattr(task, "merged_sha", None) or "").strip()
            and int(getattr(project, "max_dev_concurrency", 0) or 0) > 0
        )
        if holds_slot:
            lines.append("- 槽位提示：暂停中仍占用该项目开发并发槽位以防止并发冲突，恢复继续或取消后释放。")
        lines.append("- 下一步：请在 DevFlow 控制台或飞书话题回复处理意见继续执行，或取消后重新同步。")
    elif event == "failed":
        lines.append(f"❌ **任务执行失败**（任务 `{task_id}` · `FAILED`）")
        if safe_detail:
            lines.append(f"- 原因：{safe_detail}")
        lines.append("- 如需重试，可在 DevFlow 控制台点击「重新同步」基于最新 Issue 重新建单。")
    elif event == "cancelled":
        lines.append(f"🛑 **任务已取消**（任务 `{task_id}` · `CANCELLED`）")
        if safe_detail:
            lines.append(f"- 原因：{safe_detail}")
        lines.append("- 如需重新处理，可在 DevFlow 控制台点击「重新同步」拉取最新 Issue 重新建单。")
    elif event == "awaiting_release":
        lines.append(f"📦 **代码已合并，等待人工确认发布**（任务 `{task_id}` · `AWAITING_RELEASE`）")
        if safe_pr:
            lines.append(f"- 关联 PR：{safe_pr}")
        if safe_detail:
            lines.append(f"- 发布计划：{safe_detail}")
        lines.append("- 下一步：请在 DevFlow 控制台点击「执行发布」或在飞书话题回复 `release`。")
    elif event == "release_failed":
        lines.append(f"⚠️ **代码已合并，但发布失败**（任务 `{task_id}` · `RELEASE_FAILED`）")
        if safe_pr:
            lines.append(f"- 关联 PR：{safe_pr}")
        if safe_detail:
            lines.append(f"- 原因：{safe_detail}")
        lines.append("- 代码保留已合并状态不回滚；修复外部环境或核实后，可在控制台点击「重试发布」或在飞书回复 `release`。")
    elif event == "done":
        lines.append(f"✅ **任务已完成并合并交付**（任务 `{task_id}` · `DONE`）")
        if safe_pr:
            lines.append(f"- 关联 PR：{safe_pr}")
        if safe_detail:
            lines.append(f"- 说明：{safe_detail}")
    else:
        lines.append(f"ℹ️ **DevFlow 状态更新**（任务 `{task_id}` · `{event}`）")
        if safe_detail:
            lines.append(f"- 详情：{safe_detail}")

    if link:
        lines.append(f"- 控制台：[查看任务详情]({link})")
    return "\n".join(lines)


def post_issue_comment(
    cfg: AppConfig,
    project: ProjectConfig,
    issue_number: int,
    body: str,
    *,
    timeout: int = 20,
) -> bool:
    """Best-effort, non-blocking GitHub Issue comment poster; failures are logged and never raised."""
    if not project.github_issues.comment_on_issue:
        return False
    num = int(issue_number or 0)
    text = str(body or "").strip()
    if num <= 0 or not text:
        return False
    try:
        _exec_gh_issue_comment(cfg, project.repository, num, text, timeout=timeout)
        return True
    except Exception as exc:
        log.warning("Failed to post GitHub Issue comment on %s#%d: %s", project.repository, num, exc)
        return False


def _extract_label_names(issue: dict[str, Any]) -> list[str]:
    raw_labels = issue.get("labels") or []
    names: list[str] = []
    if not isinstance(raw_labels, list):
        return names
    for item in raw_labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        elif isinstance(item, str):
            name = item.strip()
        else:
            name = ""
        if name:
            names.append(name)
    return names


def _extract_author_login(issue: dict[str, Any]) -> str:
    author = issue.get("author")
    if isinstance(author, dict):
        return str(author.get("login") or "").strip()
    if isinstance(author, str):
        return author.strip()
    return ""


def strip_issue_title_prefix(title: str, title_prefix: str) -> str:
    """Strip a case-insensitive leading trigger prefix (e.g. `[devflow]`) from an Issue title."""
    raw = str(title or "").strip()
    prefix = str(title_prefix or "").strip()
    if not raw or not prefix:
        return raw
    if raw.lower().startswith(prefix.lower()):
        rest = raw[len(prefix) :].lstrip(" \t:：-—–")
        return rest.strip() or raw
    return raw


def evaluate_issue_candidate(project: ProjectConfig, issue: dict[str, Any]) -> tuple[bool, str, str]:
    """Evaluate whether a GitHub Issue passes all safety fences and trigger rules.

    Returns `(accepted, matched_by, reason)`.
    """
    gi = project.github_issues
    if not gi.enabled:
        return False, "", "sync_disabled"
    if not gi.labels and not gi.title_prefix:
        return False, "", "empty_trigger_config"

    state = str(issue.get("state") or "OPEN").strip().upper()
    if state and state != "OPEN":
        return False, "", "not_open"
    if issue.get("pull_request") is not None or issue.get("isPullRequest") is True:
        return False, "", "is_pull_request"

    try:
        number = int(issue.get("number") or 0)
    except (TypeError, ValueError):
        return False, "", "invalid_number"
    if number <= 0:
        return False, "", "invalid_number"

    title = str(issue.get("title") or "").strip()
    if not title:
        return False, "", "empty_title"

    label_names = _extract_label_names(issue)
    labels_lower = {name.lower() for name in label_names}
    ignore_lower = {x.lower() for x in gi.ignore_labels if x.strip()}
    if labels_lower & ignore_lower:
        return False, "", "ignored_label"

    trigger_labels_lower = {x.lower() for x in gi.labels if x.strip()}
    label_matched = bool(trigger_labels_lower and (labels_lower & trigger_labels_lower))
    prefix = (gi.title_prefix or "").strip()
    prefix_matched = bool(prefix and title.lower().startswith(prefix.lower()))

    if not label_matched and not prefix_matched:
        return False, "", "no_trigger_match"

    author_login = _extract_author_login(issue)
    if gi.allowed_authors:
        allowed_lower = {a.lower() for a in gi.allowed_authors if a.strip()}
        if not author_login or author_login.lower() not in allowed_lower:
            return False, "", "author_not_allowed"
    elif prefix_matched and not label_matched:
        # On public repositories, anyone can write `[devflow]` in an Issue title,
        # whereas GitHub restricts applying labels to owners/collaborators.
        repo_owner = project.repository.split("/", 1)[0].strip().lower()
        if not author_login or author_login.lower() != repo_owner:
            return False, "", "prefix_requires_repo_owner"

    if label_matched and prefix_matched:
        matched_by = "label+title_prefix"
    elif label_matched:
        matched_by = "label"
    else:
        matched_by = "title_prefix"
    return True, matched_by, "matched"


def build_issue_task_payload(
    project: ProjectConfig,
    issue: dict[str, Any],
) -> tuple[str, str, str | None, str | None, str | None]:
    """Build `(task_title, request_text, preset, manual_tier, safe_url)` from a GitHub Issue."""
    from .pipeline import extract_preset, extract_tier

    number = int(issue["number"])
    raw_title = str(issue.get("title") or "").strip()
    stripped_title = strip_issue_title_prefix(raw_title, project.github_issues.title_prefix)
    raw_body = str(issue.get("body") or "").strip()

    combined = f"{stripped_title}\n{raw_body}".strip()
    preset, _ = extract_preset(combined)
    manual_tier, _ = extract_tier(combined)

    _, title_no_preset = extract_preset(stripped_title)
    _, clean_title = extract_tier(title_no_preset)
    clean_title = (clean_title or stripped_title or f"Issue #{number}")[:80]

    raw_url = str(issue.get("url") or "").strip()
    safe_url = raw_url if _HTTP_URL_RE.match(raw_url) else None

    author = _extract_author_login(issue)
    labels = _extract_label_names(issue)
    meta_parts = []
    if safe_url:
        meta_parts.append(f"链接：{safe_url}")
    if author:
        meta_parts.append(f"作者：@{author}")
    if labels:
        meta_parts.append(f"标签：{', '.join(labels)}")

    lines = [f"[GitHub Issue #{number}] {clean_title}"]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if raw_body:
        lines.append("")
        lines.append(raw_body)
    request_text = "\n".join(lines).strip()
    return clean_title, request_text, preset, manual_tier, safe_url


_REJECT_REASON_ZH: dict[str, str] = {
    "sync_disabled": "项目未开启 GitHub Issues 同步",
    "empty_trigger_config": "项目未配置触发标签或标题前缀",
    "not_open": "该 GitHub Issue 已关闭（非 Open 状态），无法重新同步",
    "is_pull_request": "该编号为 Pull Request 而非 Issue，无法同步",
    "invalid_number": "无效的 Issue 编号",
    "empty_title": "该 Issue 标题为空",
    "ignored_label": "该 Issue 包含排除标签（ignore_labels），已拒绝重新同步",
    "no_trigger_match": "该 Issue 当前未命中触发标签或标题前缀",
    "author_not_allowed": "该 Issue 作者不在允许白名单（allowed_authors）内",
    "prefix_requires_repo_owner": "该 Issue 仅命中标题前缀且作者非仓库 Owner，已按安全策略拦截",
}


class IssueSyncRunner:
    """Background poller and on-demand sync coordinator for GitHub Issues."""

    def __init__(
        self,
        orch,
        *,
        max_workers: int | None = None,
        fetcher: Callable[[AppConfig, ProjectConfig], list[dict[str, Any]]] | None = None,
        issue_fetcher: Callable[[AppConfig, ProjectConfig, int], dict[str, Any]] | None = None,
    ) -> None:
        self.orch = orch
        self._fetcher = fetcher or fetch_open_issues
        self._issue_fetcher = issue_fetcher or fetch_issue
        if max_workers is None:
            cfg_workers = getattr(
                getattr(getattr(orch, "cfg", None), "pipeline", None),
                "issue_plan_concurrency",
                DEFAULT_ISSUE_PLAN_CONCURRENCY,
            )
            resolved_workers = max(1, int(cfg_workers or DEFAULT_ISSUE_PLAN_CONCURRENCY))
        else:
            resolved_workers = max(1, int(max_workers))
        self.max_workers = resolved_workers
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="devflow-issue-plan",
        )
        self._inflight_lock = threading.Lock()
        self._inflight_task_ids: set[str] = set()
        self._locks_guard = threading.Lock()
        self._project_locks: dict[str, threading.Lock] = {}
        self._last_poll_mono: dict[str, float] = {}
        self._status_lock = threading.Lock()
        self._last_sync_status: dict[str, dict[str, Any]] = {}

    def _project_lock(self, project_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[project_id] = lock
            return lock

    def start(self) -> "IssueSyncRunner":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        try:
            self.recover_queued_tasks()
        except Exception:
            log.exception("Failed to recover queued GitHub Issue tasks on start")
        if hasattr(self.orch, "recover_queued_dev_tasks"):
            try:
                self.orch.recover_queued_dev_tasks()
            except Exception:
                log.exception("Failed to recover queued dev tasks on start")
        self._thread = threading.Thread(target=self._loop, name="devflow-issue-sync", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False)

    def _loop(self) -> None:
        while not self._stop.wait(15):
            try:
                self.tick()
            except Exception:
                log.exception("Unhandled error in GitHub Issues sync loop")

    def snapshot_status(self) -> dict[str, dict[str, Any]]:
        with self._status_lock:
            return {pid: dict(val) for pid, val in self._last_sync_status.items()}

    def get_project_status(self, project_id: str) -> dict[str, Any] | None:
        with self._status_lock:
            val = self._last_sync_status.get(project_id)
            return dict(val) if val else None

    def tick(self, *, now_mono: float | None = None, async_plan: bool = True) -> dict[str, dict[str, Any]]:
        """Background scheduled polling. NEVER auto-resyncs CANCELLED/FAILED issues to prevent token loops."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        results: dict[str, dict[str, Any]] = {}
        for project in list(self.orch.cfg.projects.values()):
            if not project.github_issues.enabled:
                continue
            interval = max(30, int(project.github_issues.poll_interval_sec))
            last_run = self._last_poll_mono.get(project.id)
            if last_run is not None and (now - last_run) < interval:
                continue
            self._last_poll_mono[project.id] = now
            try:
                results[project.id] = self.sync_project(
                    project.id, async_plan=async_plan, resync_terminated=False
                )
            except Exception as exc:
                log.warning("Scheduled GitHub Issues sync failed for %s: %s", project.id, exc)
                results[project.id] = {
                    "project_id": project.id,
                    "enabled": True,
                    "scanned": 0,
                    "matched": 0,
                    "created": 0,
                    "resynced": 0,
                    "skipped_existing": 0,
                    "skipped_filtered": 0,
                    "created_tasks": [],
                    "error": str(exc),
                }
        return results

    def sync_all(self, *, async_plan: bool = True, resync_terminated: bool = False) -> dict[str, Any]:
        per_project: list[dict[str, Any]] = []
        totals = {
            "scanned": 0,
            "matched": 0,
            "created": 0,
            "resynced": 0,
            "skipped_existing": 0,
            "skipped_filtered": 0,
        }
        for project in list(self.orch.cfg.projects.values()):
            if not project.github_issues.enabled:
                continue
            try:
                res = self.sync_project(
                    project.id, async_plan=async_plan, resync_terminated=resync_terminated
                )
            except Exception as exc:
                log.warning("Manual GitHub Issues sync_all failed for %s: %s", project.id, exc)
                res = {
                    "project_id": project.id,
                    "enabled": True,
                    "scanned": 0,
                    "matched": 0,
                    "created": 0,
                    "resynced": 0,
                    "skipped_existing": 0,
                    "skipped_filtered": 0,
                    "created_tasks": [],
                    "error": str(exc),
                }
            per_project.append(res)
            for key in totals:
                totals[key] += int(res.get(key) or 0)
        return {**totals, "projects": per_project}

    def _enqueue_plan_task(self, task_id: str, manual_tier: str | None = None) -> bool:
        """Idempotently enqueue a task for async planning; returns False if already in-flight."""
        with self._inflight_lock:
            if task_id in self._inflight_task_ids:
                return False
            self._inflight_task_ids.add(task_id)
        try:
            self._executor.submit(self._run_plan_safe, task_id, manual_tier)
        except Exception:
            with self._inflight_lock:
                self._inflight_task_ids.discard(task_id)
            raise
        return True

    def recover_queued_tasks(self) -> list[str]:
        """Re-enqueue persisted QUEUED GitHub Issue tasks on boot; idempotent across repeated calls."""
        if not hasattr(self.orch.store, "list_queued_issue_tasks"):
            return []
        queued = self.orch.store.list_queued_issue_tasks()
        enqueued: list[str] = []
        for task in queued:
            if task.status != "QUEUED" or (task.plan_json or "").strip():
                continue
            if hasattr(self.orch, "registry") and self.orch.registry.is_cancelled(task.id):
                continue
            manual_tier = (
                self.orch.store.get_issue_task_manual_tier(task.id)
                if hasattr(self.orch.store, "get_issue_task_manual_tier")
                else None
            )
            if self._enqueue_plan_task(task.id, manual_tier):
                self.orch.store.log_event(
                    task.id,
                    "QUEUED",
                    "queue_recovered",
                    "服务启动自动恢复排队任务，重新加入规划队列",
                    {"issue_number": task.issue_number, "manual_tier": manual_tier},
                )
                enqueued.append(task.id)
        return enqueued

    def _run_plan_safe(self, task_id: str, manual_tier: str | None) -> None:
        try:
            if hasattr(self.orch, "registry") and self.orch.registry.is_cancelled(task_id):
                return
            task = self.orch.store.get_task(task_id)
            if task is None or task.status in {"DONE", "FAILED", "CANCELLED"}:
                return
            self.orch.run_plan_stage(task_id, manual_tier=manual_tier, from_queue=True)
        except Exception as exc:
            log.exception("Async plan stage failed for issue task %s", task_id)
            if hasattr(self.orch, "fail_task"):
                try:
                    self.orch.fail_task(task_id, f"规划阶段异常：{exc}")
                except Exception:
                    log.exception("Failed to transition task %s to FAILED", task_id)
        finally:
            with self._inflight_lock:
                self._inflight_task_ids.discard(task_id)

    def _create_task_for_issue(
        self,
        project: ProjectConfig,
        issue: dict[str, Any],
        *,
        matched_by: str,
        allow_resync: bool,
        is_resync: bool,
        previous_task_ids: list[str] | None = None,
        async_plan: bool = True,
    ):
        issue_number = int(issue["number"])
        clean_title, request_text, preset, manual_tier, safe_url = build_issue_task_payload(project, issue)
        release_text = extract_release_instruction(str(issue.get("body") or "")) or None
        local_root = f"gh-{project.id}-{issue_number}-{uuid.uuid4().hex[:8]}"
        root_message_id = local_root
        if self.orch.notifier.enabled:
            tag = "重新同步 " if is_resync else ""
            notice = f"[{tag}GitHub Issue #{issue_number}] {project.label}: {clean_title}"
            if safe_url:
                notice += f"\n{safe_url}"
            dedup_key = (
                f"gh-issue-{project.id}-{issue_number}-resync-{uuid.uuid4().hex[:8]}"
                if is_resync
                else f"gh-issue-{project.id}-{issue_number}"
            )
            try:
                sent_id = self.orch.notifier.send_chat(
                    self.orch.cfg.feishu.chat_id,
                    notice,
                    dedup_key,
                )
                if sent_id:
                    root_message_id = sent_id
            except Exception as exc:
                log.warning(
                    "Failed to create Feishu root message for %s#%d, falling back to local root: %s",
                    project.id,
                    issue_number,
                    exc,
                )

        initial_status = "QUEUED" if async_plan else "PLANNING"

        def _insert(root_id: str):
            return self.orch.store.create_issue_task(
                chat_id=self.orch.cfg.feishu.chat_id,
                root_message_id=root_id,
                thread_id=root_id,
                project_id=project.id,
                request_text=request_text,
                preset=preset,
                issue_number=issue_number,
                issue_url=safe_url,
                issue_title=str(issue.get("title") or ""),
                title=clean_title,
                allow_resync=allow_resync,
                release_text=release_text,
                initial_status=initial_status,
            )

        try:
            task = _insert(root_message_id)
        except sqlite3.IntegrityError:
            if root_message_id == local_root:
                raise
            log.warning(
                "Feishu root_message_id collision for %s#%d (%s), falling back to local root %s",
                project.id,
                issue_number,
                root_message_id,
                local_root,
            )
            task = _insert(local_root)

        if task is None:
            return None

        prev_ids = list(previous_task_ids or [])
        if is_resync:
            self.orch.store.log_event(
                task.id,
                task.status,
                "issue_resynced",
                f"重新同步 GitHub Issue #{issue_number}（命中：{matched_by}）",
                {
                    "project_id": project.id,
                    "issue_number": issue_number,
                    "issue_url": safe_url,
                    "matched_by": matched_by,
                    "previous_task_ids": prev_ids,
                    "manual_tier": manual_tier,
                },
            )
            if hasattr(self.orch, "notify_issue_lifecycle"):
                self.orch.notify_issue_lifecycle(
                    task,
                    "resynced",
                    matched_by=matched_by,
                    previous_task_id=prev_ids[0] if prev_ids else None,
                )
        else:
            self.orch.store.log_event(
                task.id,
                task.status,
                "issue_synced",
                f"同步 GitHub Issue #{issue_number}（命中：{matched_by}）",
                {
                    "project_id": project.id,
                    "issue_number": issue_number,
                    "issue_url": safe_url,
                    "matched_by": matched_by,
                    "manual_tier": manual_tier,
                },
            )
            if hasattr(self.orch, "notify_issue_lifecycle"):
                self.orch.notify_issue_lifecycle(
                    task,
                    "created",
                    matched_by=matched_by,
                )

        if async_plan:
            self._enqueue_plan_task(task.id, manual_tier)
        else:
            self.orch.run_plan_stage(task.id, manual_tier=manual_tier)
        return task

    def resync_issue(
        self,
        project_id: str,
        issue_number: int,
        *,
        async_plan: bool = True,
    ) -> dict[str, Any]:
        """Explicitly resync a single GitHub Issue whose prior tasks are all CANCELLED or FAILED."""
        num = int(issue_number)
        if num <= 0:
            raise IssueResyncRejectedError("无效的 Issue 编号")
        project = self.orch.cfg.projects.get(project_id)
        if project is None:
            raise KeyError(project_id)

        with self._project_lock(project_id):
            project = self.orch.cfg.projects.get(project_id)
            if project is None:
                raise KeyError(project_id)
            if not project.github_issues.enabled:
                raise IssueResyncRejectedError(_REJECT_REASON_ZH["sync_disabled"])

            prev_tasks = self.orch.store.get_issue_tasks(project.id, num)
            blocking = [
                t for t in prev_tasks
                if t.status not in {"CANCELLED", "FAILED"} or bool(t.merged_sha and str(t.merged_sha).strip())
            ]
            if blocking:
                b = blocking[0]
                if b.merged_sha and str(b.merged_sha).strip():
                    raise IssueResyncConflictError(
                        f"Issue #{num} 关联任务 {b.id} 代码已合并（{b.merged_sha[:8]}），禁止重新同步"
                    )
                raise IssueResyncConflictError(
                    f"Issue #{num} 已存在状态为 {b.status} 的关联任务 {b.id}，无法重复同步"
                )

            issue = self._issue_fetcher(self.orch.cfg, project, num)
            if not isinstance(issue, dict):
                raise RuntimeError(f"Unexpected issue payload for {project.repository}#{num}")
            issue.setdefault("number", num)
            accepted, matched_by, reason = evaluate_issue_candidate(project, issue)
            if not accepted:
                raise IssueResyncRejectedError(
                    _REJECT_REASON_ZH.get(reason, f"Issue #{num} 未通过同步规则校验（{reason}）")
                )

            prev_ids = [t.id for t in prev_tasks]
            task = self._create_task_for_issue(
                project,
                issue,
                matched_by=matched_by,
                allow_resync=True,
                is_resync=bool(prev_ids) or self.orch.store.is_issue_synced(project.id, num),
                previous_task_ids=prev_ids,
                async_plan=async_plan,
            )
            if task is None:
                raise IssueResyncConflictError(f"Issue #{num} 正在被并发同步或已有进行中任务")

            return {
                "task_id": task.id,
                "project_id": project.id,
                "issue_number": num,
                "title": task.display_title,
                "issue_url": task.issue_url,
                "previous_task_ids": prev_ids,
            }

    def sync_project(
        self,
        project_id: str,
        *,
        async_plan: bool = True,
        resync_terminated: bool = False,
    ) -> dict[str, Any]:
        project = self.orch.cfg.projects.get(project_id)
        if project is None:
            raise KeyError(project_id)
        if not project.github_issues.enabled:
            return {
                "project_id": project_id,
                "enabled": False,
                "scanned": 0,
                "matched": 0,
                "created": 0,
                "resynced": 0,
                "skipped_existing": 0,
                "skipped_filtered": 0,
                "created_tasks": [],
                "error": None,
            }

        with self._project_lock(project_id):
            # Re-read project config after acquiring lock in case hot reload disabled it
            project = self.orch.cfg.projects.get(project_id)
            if project is None:
                raise KeyError(project_id)
            if not project.github_issues.enabled:
                return {
                    "project_id": project_id,
                    "enabled": False,
                    "scanned": 0,
                    "matched": 0,
                    "created": 0,
                    "resynced": 0,
                    "skipped_existing": 0,
                    "skipped_filtered": 0,
                    "created_tasks": [],
                    "error": None,
                }

            now_iso = _utc_now()
            try:
                issues = self._fetcher(self.orch.cfg, project)
            except Exception as exc:
                err_msg = str(exc)
                with self._status_lock:
                    self._last_sync_status[project_id] = {
                        "synced_at": now_iso,
                        "scanned": 0,
                        "matched": 0,
                        "created": 0,
                        "resynced": 0,
                        "skipped_existing": 0,
                        "skipped_filtered": 0,
                        "error": err_msg,
                    }
                raise

            scanned = len(issues)
            matched = 0
            created = 0
            resynced = 0
            skipped_existing = 0
            skipped_filtered = 0
            created_tasks: list[dict[str, Any]] = []

            for issue in issues:
                accepted, matched_by, _reason = evaluate_issue_candidate(project, issue)
                if not accepted:
                    skipped_filtered += 1
                    continue
                matched += 1
                issue_number = int(issue["number"])
                already_synced = self.orch.store.is_issue_synced(project.id, issue_number)
                allow_resync = False
                prev_ids: list[str] = []
                if already_synced:
                    if resync_terminated and self.orch.store.can_resync_issue(project.id, issue_number):
                        allow_resync = True
                        prev_ids = [t.id for t in self.orch.store.get_issue_tasks(project.id, issue_number)]
                    else:
                        skipped_existing += 1
                        continue

                task = self._create_task_for_issue(
                    project,
                    issue,
                    matched_by=matched_by,
                    allow_resync=allow_resync,
                    is_resync=allow_resync,
                    previous_task_ids=prev_ids,
                    async_plan=async_plan,
                )
                if task is None:
                    skipped_existing += 1
                    continue

                created += 1
                if allow_resync:
                    resynced += 1
                created_tasks.append(
                    {
                        "task_id": task.id,
                        "issue_number": issue_number,
                        "title": task.display_title,
                        "issue_url": task.issue_url,
                        "resynced": allow_resync,
                    }
                )

            summary = {
                "synced_at": now_iso,
                "scanned": scanned,
                "matched": matched,
                "created": created,
                "resynced": resynced,
                "skipped_existing": skipped_existing,
                "skipped_filtered": skipped_filtered,
                "error": None,
            }
            with self._status_lock:
                self._last_sync_status[project_id] = dict(summary)
            return {
                "project_id": project_id,
                "enabled": True,
                "created_tasks": created_tasks,
                **summary,
            }
