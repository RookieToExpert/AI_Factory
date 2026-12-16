"""GitHub Issues polling, filtering, and task synchronization via `gh` CLI."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import re
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env

log = logging.getLogger("devflow.github_issues")

_ISSUE_JSON_FIELDS = "number,title,body,labels,author,url,createdAt,updatedAt"
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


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


class IssueSyncRunner:
    """Background poller and on-demand sync coordinator for GitHub Issues."""

    def __init__(
        self,
        orch,
        *,
        max_workers: int = 2,
        fetcher: Callable[[AppConfig, ProjectConfig], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.orch = orch
        self._fetcher = fetcher or fetch_open_issues
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="devflow-issue-plan",
        )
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
                results[project.id] = self.sync_project(project.id, async_plan=async_plan)
            except Exception as exc:
                log.warning("Scheduled GitHub Issues sync failed for %s: %s", project.id, exc)
                results[project.id] = {
                    "project_id": project.id,
                    "enabled": True,
                    "scanned": 0,
                    "matched": 0,
                    "created": 0,
                    "skipped_existing": 0,
                    "skipped_filtered": 0,
                    "created_tasks": [],
                    "error": str(exc),
                }
        return results

    def sync_all(self, *, async_plan: bool = True) -> dict[str, Any]:
        per_project: list[dict[str, Any]] = []
        totals = {"scanned": 0, "matched": 0, "created": 0, "skipped_existing": 0, "skipped_filtered": 0}
        for project in list(self.orch.cfg.projects.values()):
            if not project.github_issues.enabled:
                continue
            res = self.sync_project(project.id, async_plan=async_plan)
            per_project.append(res)
            for key in totals:
                totals[key] += int(res.get(key) or 0)
        return {**totals, "projects": per_project}

    def _run_plan_safe(self, task_id: str, manual_tier: str | None) -> None:
        try:
            self.orch.run_plan_stage(task_id, manual_tier=manual_tier)
        except Exception:
            log.exception("Async plan stage failed for issue task %s", task_id)

    def sync_project(self, project_id: str, *, async_plan: bool = True) -> dict[str, Any]:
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
                        "skipped_existing": 0,
                        "skipped_filtered": 0,
                        "error": err_msg,
                    }
                raise

            scanned = len(issues)
            matched = 0
            created = 0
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
                if self.orch.store.is_issue_synced(project.id, issue_number):
                    skipped_existing += 1
                    continue

                clean_title, request_text, preset, manual_tier, safe_url = build_issue_task_payload(project, issue)
                local_root = f"gh-{project.id}-{issue_number}-{uuid.uuid4().hex[:8]}"
                root_message_id = local_root
                if self.orch.notifier.enabled:
                    notice = f"[GitHub Issue #{issue_number}] {project.label}: {clean_title}"
                    if safe_url:
                        notice += f"\n{safe_url}"
                    try:
                        sent_id = self.orch.notifier.send_chat(
                            self.orch.cfg.feishu.chat_id,
                            notice,
                            f"gh-issue-{project.id}-{issue_number}",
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

                task = self.orch.store.create_issue_task(
                    chat_id=self.orch.cfg.feishu.chat_id,
                    root_message_id=root_message_id,
                    thread_id=root_message_id,
                    project_id=project.id,
                    request_text=request_text,
                    preset=preset,
                    issue_number=issue_number,
                    issue_url=safe_url,
                    issue_title=str(issue.get("title") or ""),
                    title=clean_title,
                )
                if task is None:
                    skipped_existing += 1
                    continue

                created += 1
                self.orch.store.log_event(
                    task.id,
                    "PLANNING",
                    "issue_synced",
                    f"同步 GitHub Issue #{issue_number}（命中：{matched_by}）",
                    {
                        "project_id": project.id,
                        "issue_number": issue_number,
                        "issue_url": safe_url,
                        "matched_by": matched_by,
                    },
                )
                created_tasks.append(
                    {
                        "task_id": task.id,
                        "issue_number": issue_number,
                        "title": task.display_title,
                        "issue_url": safe_url,
                    }
                )
                if async_plan:
                    self._executor.submit(self._run_plan_safe, task.id, manual_tier)
                else:
                    self.orch.run_plan_stage(task.id, manual_tier=manual_tier)

            summary = {
                "synced_at": now_iso,
                "scanned": scanned,
                "matched": matched,
                "created": created,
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
