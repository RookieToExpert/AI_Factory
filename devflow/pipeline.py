"""Deterministic 4-stage pipeline state machine with 6 hard-coded circuit breakers.

State graph (strictly unidirectional except bounded AUDITING -> DEVELOPING):
  PLANNING -> AWAITING_GO -> DEVELOPING -> AUDITING -> RELEASING -> DONE
                                 ^            |
                                 +-- (<=2) ---+
  Any stage -> NEEDS_USER (0 tokens until user replies) | CANCELLED | FAILED
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

from .config import AppConfig, ProjectConfig, RoleConfig
from .deploy import run_post_merge_deploy, schedule_idle_reload
from .feishu import IncomingMessage, Notifier
from .web import task_web_url
from .git_ops import (
    commit_worktree_changes,
    create_worktree,
    ensure_clean_mirror,
    get_diff_between,
    merge_pr_locked,
    push_and_upsert_pr,
    rebase_worktree_onto_default,
    remove_worktree,
    run_project_tests,
    verify_release_checkout,
    verify_and_clean_worktree,
)
from .prompts import (
    AUDIT_SCHEMA,
    DEV_SCHEMA,
    PLAN_REVIEW_SCHEMA,
    PLAN_SCHEMA,
    RELEASE_SCHEMA,
    build_audit_prompt,
    build_dev_prompt,
    build_plan_prompt,
    build_plan_review_prompt,
    build_plan_revision_prompt,
    build_release_prompt,
)
from .readonly_guard import ReadOnlyViolation
from .runners import (
    CLIRunner,
    CancelledError,
    ModelCapacityError,
    ModelRateLimitError,
    ProcessRegistry,
    detect_host_capabilities,
    format_host_capabilities,
)
from .store import ACTIVE_STATES, TERMINAL_STATES, Task, TaskStore
from .memory import MemoryStore

log = logging.getLogger("devflow.pipeline")

_APPROVE_WORDS = frozenset({"go", "ok", "yes", "y", "确认", "批准", "同意", "开工", "开始", "干", "approve", "lgtm"})
_CANCEL_WORDS = frozenset({"stop", "cancel", "abort", "取消", "停止", "终止", "算了"})
_STATUS_WORDS = frozenset({"status", "状态", "进度", "list"})
_HELP_WORDS = frozenset({"help", "帮助", "?"})
_TRIVIAL_ACK_WORDS = frozenset({
    "ok", "好的", "好", "收到", "谢谢", "感谢", "多谢", "棒", "赞", "nice", "thanks", "thx", "ty", "lgtm", "great", "cool", "👌", "👍",
})


_WARM_DEV_SESSION_TTL_SEC = 600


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


def extract_preset(text: str) -> tuple[str | None, str]:
    preset: str | None = None
    for tag in ("heavy", "fast"):
        pattern = re.compile(rf"(?:^|[\s。，！!?,;；])#{tag}(?=[\s。，！!?,;；]|$)", re.IGNORECASE)
        if pattern.search(text):
            preset = tag
            text = re.sub(rf"#{tag}(?=[\s。，！!?,;；]|$)", " ", text, flags=re.IGNORECASE)
    return preset, re.sub(r"\s+", " ", text).strip()


class Orchestrator:
    def __init__(
        self,
        cfg: AppConfig,
        store: TaskStore,
        notifier: Notifier,
        runner: CLIRunner | None = None,
        registry: ProcessRegistry | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.registry = registry or ProcessRegistry()
        self.runner = runner or CLIRunner(cfg, self.registry)
        self.memory = MemoryStore(cfg.memory_dir, cfg.repos_dir)
        # Per-project merge queue lock (serializes RELEASING merge + deploy only; dev & audit run in parallel!)
        self._project_locks: dict[str, threading.Lock] = {
            pid: threading.Lock() for pid in cfg.projects
        }
        # Short-lived per-project mirror lock (protects repos/<pid> git fetch/worktree add/remove)
        self._mirror_locks: dict[str, threading.Lock] = {
            pid: threading.Lock() for pid in cfg.projects
        }
        self._task_locks_guard = threading.Lock()
        self._task_locks: dict[str, threading.Lock] = {}

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._task_locks.setdefault(task_id, threading.Lock())

    def _merge_lock(self, project_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._project_locks.setdefault(project_id, threading.Lock())

    def _mirror_lock(self, project_id: str) -> threading.Lock:
        with self._task_locks_guard:
            return self._mirror_locks.setdefault(project_id, threading.Lock())

    def _post_notification(self, **kwargs: Any) -> None:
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
        """Load audit and release acceptance verdicts from SQLite so review standards survive restarts and pauses."""
        reviews: list[dict[str, Any]] = []
        for event in self.store.list_events(task_id):
            stage = event.get("stage")
            kind = event.get("kind")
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

        # 2. Top-level message in group: require @mention when configured
        if self.cfg.feishu.require_mention and not msg.mentioned_bot:
            return

        lower = msg.text.strip().lower()
        if lower in _STATUS_WORDS:
            self._reply_status(msg.message_id)
            return
        if lower in _HELP_WORDS:
            self._reply_help(msg.message_id)
            return

        preset, clean_text = extract_preset(msg.text)
        if not clean_text:
            return

        project_hint = self.cfg.match_project_hint(clean_text)
        task = self.store.create_task(
            chat_id=msg.chat_id,
            root_message_id=msg.message_id,
            thread_id=msg.thread_id,
            project_id=project_hint,
            request_text=clean_text,
            preset=preset,
        )
        self.store.log_event(task.id, "PLANNING", "created", f"收到需求: {clean_text[:120]}")
        self.notifier.post(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=(
                f"收到任务 `{task.id}`"
                + (f"（候选项目：`{project_hint}`）" if project_hint else "")
                + (f" [档位: #{preset}]" if preset else "")
                + "，总指挥正在读取项目架构并生成方案（Plan）..."
            ),
            dedup_key=f"ack-{task.id}",
        )
        self.run_plan_stage(task.id)

    def _handle_thread_reply(self, task: Task, msg: IncomingMessage) -> None:
        normalized = msg.text.strip().lower().strip("。！!., ")

        # Hard circuit breaker #5: instant cancel at any non-terminal state
        if normalized in _CANCEL_WORDS:
            if task.status in TERMINAL_STATES:
                self.notifier.post(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 当前已是终态 `{task.status}`。",
                    dedup_key=f"cancel-noop-{msg.message_id}",
                )
                return
            self.cancel_task(task.id, reason="用户在飞书话题中主动取消")
            return

        if normalized in _STATUS_WORDS:
            self.notifier.post(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=self._format_task_brief(task),
                dedup_key=f"status-{msg.message_id}",
            )
            return

        if task.status in TERMINAL_STATES:
            feedback = msg.text.strip()
            if not feedback or normalized in _TRIVIAL_ACK_WORDS:
                return
            prev_status = task.status
            prev_pr = f"（上次 PR：{task.pr_url}）" if task.pr_url else ""
            self.store.append_user_note(
                task.id,
                "FOLLOWUP",
                f"[基于已结束状态 {prev_status}{prev_pr} 的后续反馈] {feedback}",
            )
            self.registry.clear_cancel(task.id)
            self.store.update_task(
                task.id,
                status="PLANNING",
                paused_stage=None,
                branch_name=None,
                worktree_path=None,
                base_sha=None,
                head_sha=None,
                pr_number=None,
                pr_url=None,
                rework_count=0,
                last_diff_hash=None,
                last_question=None,
                error_message=None,
            )
            self.store.log_event(task.id, "PLANNING", "reopened", f"同话题继续反馈: {feedback[:120]}")
            self._post_notification(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=(
                    f"🔄 已在同一话题重新打开 `{task.id}`"
                    + (f"（项目：`{task.project_id}`）" if task.project_id else "")
                    + "，总指挥正在基于最新主干代码与你的反馈修订方案..."
                ),
                dedup_key=f"reopen-{msg.message_id}",
                fallback_url=task_web_url(self.cfg, task.id, "plan"),
            )
            self.run_plan_stage(task.id)
            return

        if task.status in ACTIVE_STATES:
            self.notifier.post(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=f"`{task.id}` 正在执行 `{task.status}` 阶段，请稍候；如需强停请回复 `stop`。",
                dedup_key=f"busy-{msg.message_id}",
            )
            return

        if task.status == "AWAITING_GO":
            if normalized in _APPROVE_WORDS:
                self.notifier.post(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 方案已确认，开始自动执行：开发 → 审核 → 合并发布。",
                    dedup_key=f"go-{msg.message_id}",
                )
                self.run_delivery_stages(task.id)
            else:
                self.store.append_user_note(task.id, "PLAN_REVISION", msg.text.strip())
                self.notifier.post(
                    role="supervisor",
                    parent_message_id=task.root_message_id,
                    text=f"`{task.id}` 已收到你的修改意见，总指挥正在修订 Plan...",
                    dedup_key=f"revise-{msg.message_id}",
                )
                self.run_plan_stage(task.id)
            return

        if task.status == "NEEDS_USER":
            stage = task.paused_stage or "PLANNING"
            target_roles = [r for r in msg.mentioned_roles if r != "supervisor"]
            target_role = target_roles[0] if target_roles else ""
            if target_role == "audit" and task.head_sha:
                stage = "AUDITING"
            elif target_role == "dev":
                stage = "DEVELOPING"
            elif target_role == "release" and task.pr_url and not (
                task.paused_stage == "DEVELOPING" and "rebase" in (task.last_question or "").lower()
            ):
                stage = "RELEASING"
            if normalized not in {"retry", "继续", "resume"}:
                self.store.append_user_note(task.id, f"{stage}@{target_role}" if target_role else stage, msg.text.strip())
            self.registry.clear_cancel(task.id)
            # If paused after hitting max_rework, user guidance grants 1 fresh rework pass
            if stage == "DEVELOPING" and task.rework_count >= self.cfg.pipeline.max_rework:
                self.store.update_task(task.id, rework_count=max(0, self.cfg.pipeline.max_rework - 1))
            is_conflict_resume = (
                stage == "DEVELOPING" and "rebase" in (task.last_question or "").lower()
            )
            resume_text = (
                f"🔀 `{task.id}` 已收到你的指示，将在原分支交由开发 Bot 解决与最新主干的合并冲突并复测..."
                if is_conflict_resume
                else f"`{task.id}` 已收到你的指示，从 `{stage}` 阶段继续执行..."
            )
            self.notifier.post(
                role="supervisor",
                parent_message_id=task.root_message_id,
                text=resume_text,
                dedup_key=f"resume-{msg.message_id}",
            )
            if stage == "PLANNING":
                self.run_plan_stage(task.id)
            else:
                self.run_delivery_stages(task.id, start_stage=stage)

    # ------------------------------------------------------------------
    # Cancel / Status helpers
    # ------------------------------------------------------------------
    def cancel_task(self, task_id: str, reason: str = "cancelled") -> None:
        killed = self.registry.cancel(task_id)
        task = self.store.get_task(task_id)
        if not task:
            return
        self.store.update_task(task_id, status="CANCELLED", error_message=reason)
        self.store.log_event(task_id, task.status, "cancelled", f"{reason} (killed_proc={killed})")
        if task.project_id and task.worktree_path and task.project_id in self.cfg.projects:
            try:
                with self._mirror_lock(task.project_id):
                    remove_worktree(self.cfg, self.cfg.projects[task.project_id], Path(task.worktree_path))
            except Exception:
                log.exception("Worktree cleanup failed for %s", task_id)
        self._post_notification(
            role="supervisor",
            parent_message_id=task.root_message_id,
            text=f"🛑 `{task_id}` 已终止（{reason}）。" + ("已强杀运行中的子进程。" if killed else ""),
            dedup_key=f"cancelled-{task_id}",
        )

    def _make_failover_notifier(self, task: Task, role: str, stage_tag: str):
        def _notify(prev_cfg, next_cfg, _reason: str) -> None:
            self.store.log_event(
                task.id,
                stage_tag,
                "model_failover",
                f"{prev_cfg.cli}/{prev_cfg.model} -> {next_cfg.cli}/{next_cfg.model} ({next_cfg.effort})",
            )
            self.notifier.post(
                role=role,
                parent_message_id=task.root_message_id,
                text=(
                    f"⚠️ `{prev_cfg.cli}/{prev_cfg.model}` 当前上游满载，"
                    f"已自动切换至 `{next_cfg.cli}/{next_cfg.model}` (`{next_cfg.effort}`) 继续执行..."
                ),
                dedup_key=f"failover-{stage_tag}-{prev_cfg.model}-{next_cfg.model}-{int(time.time())}",
            )
        return _notify

    def _make_heartbeat_notifier(self, task: Task, role: str, stage_label: str):
        def _beat(elapsed_sec: int, last_action: str) -> None:
            mins, secs = divmod(elapsed_sec, 60)
            self.notifier.post(
                role=role,
                parent_message_id=task.root_message_id,
                text=(
                    f"⏳ `{task.id}` {stage_label}仍在推进中"
                    f"（已运行 {mins}m{secs:02d}s，最近动作：{last_action}）。可随时回复 `stop` 中止。"
                ),
                dedup_key=f"hb-{stage_label}-{elapsed_sec // 60}-{task.updated_at}",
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

    def _pause_for_user(self, task_id: str, stage: str, role: str, question: str) -> None:
        task = self.store.update_task(
            task_id,
            status="NEEDS_USER",
            paused_stage=stage,
            last_question=question,
        )
        self.store.log_event(task_id, stage, "needs_user", question)
        log.warning("Task %s paused at %s (NEEDS_USER): %s", task_id, stage, question[:200])
        self._post_notification(
            role=role,
            parent_message_id=task.root_message_id,
            text=(
                f"⏸ `{task_id}` 在 `{stage}` 阶段暂停，需要你拍板：\n\n"
                f"{question}\n\n"
                "请在当前话题直接回复你的决定（将从断点继续，当前 0 Token 消耗），或回复 `cancel` 终止。"
            ),
            dedup_key=f"pause-{stage}-{task.updated_at}",
            mention_owner=True,
            fallback_url=task_web_url(self.cfg, task_id, "plan"),
        )

    # ------------------------------------------------------------------
    # Stage 1: Supervisor Plan (agy)
    # ------------------------------------------------------------------
    def run_plan_stage(self, task_id: str) -> Task:
        with self._task_lock(task_id):
            task = self.store.get_task(task_id)
            assert task is not None
            self.registry.clear_cancel(task_id)
            task = self.store.update_task(task_id, status="PLANNING", paused_stage=None, error_message=None)
            plan_ro_warnings: list[str] = []

            try:
                add_dirs: list[Path] = []
                if task.project_id and task.project_id in self.cfg.projects:
                    with self._mirror_lock(task.project_id):
                        mirror = ensure_clean_mirror(self.cfg, self.cfg.projects[task.project_id])
                    add_dirs.append(mirror)
                else:
                    for pid in self.cfg.projects:
                        repo_dir = self.cfg.repos_dir / pid
                        if repo_dir.is_dir():
                            add_dirs.append(repo_dir)

                role_cfg = self.cfg.role_with_preset("supervisor", task.preset)
                attach_paths = self._extract_attachment_paths(task)
                if attach_paths and self.cfg.attachments_dir.is_dir():
                    add_dirs.append(self.cfg.attachments_dir)
                resume_sid = task.plan_session_id if role_cfg.cli == "agy" else None
                if resume_sid:
                    latest_note = task.user_notes[-1]["text"] if task.user_notes else ""
                    if latest_note:
                        prompt = (
                            f"请结合用户最新补充/修订意见，直接基于前面已查到的代码与线上事实更新方案并输出严格 JSON：\n"
                            f"用户补充：{latest_note}\n"
                            f"（不要重复之前已经做过的探查，除非绝对必要。）"
                        )
                    else:
                        prompt = (
                            "刚才会话因上限暂停。请直接基于前面已经查到的所有代码和线上探查事实，"
                            "不要重复之前的探查，直接收敛并输出最终严格 JSON Plan。"
                        )
                else:
                    prompt = build_plan_prompt(self.cfg, task.request_text, task.project_id, task.user_notes,
                                               memory_context=self.memory.compose_for("supervisor", task.project_id), bot_name=role_cfg.display_name, custom_system_prompt=role_cfg.system_prompt,
                                               host_capabilities=format_host_capabilities(detect_host_capabilities(self.cfg)),
                                               attachments=[str(p) for p in attach_paths])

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
                return self.store.get_task(task_id)  # type: ignore[return-value]
            except Exception as exc:
                self._pause_for_user(task_id, "PLANNING", "supervisor", f"总指挥生成方案出错：{exc}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

            self._record_readonly_violation(task_id, "PLANNING", role_cfg, res, plan_ro_warnings)

            plan = res.data
            status = plan.get("status")
            if status in ("needs_user", "blocked"):
                ro_suffix = ("\n" + "\n".join(plan_ro_warnings)) if plan_ro_warnings else ""
                q = plan.get("question") or plan.get("summary") or "总指挥需要你补充需求细节。"
                self._pause_for_user(task_id, "PLANNING", "supervisor", f"{q}{ro_suffix}")
                return self.store.get_task(task_id)  # type: ignore[return-value]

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
            if self.cfg.pipeline.plan_review:
                if task.preset == "fast":
                    log.info("Task %s uses #fast preset; skipping plan cross-review", task_id)
                    self.store.log_event(task_id, "PLANNING", "plan_review_skipped", "#fast 预设跳过方案交叉复核")
                    review_record = {"status": "skipped", "reason": "#fast 预设跳过复核"}
                elif "plan_reviewer" not in self.cfg.roles:
                    log.warning(
                        "Task %s: pipeline.plan_review=True but role 'plan_reviewer' is not configured; skipping",
                        task_id,
                    )
                    self.store.log_event(task_id, "PLANNING", "plan_review_skipped", "未配置 plan_reviewer 角色")
                    review_record = {"status": "skipped", "reason": "未配置 plan_reviewer 角色"}
                else:
                    reviewer_cfg = self.cfg.role_with_preset("plan_reviewer", task.preset)
                    host_caps = format_host_capabilities(detect_host_capabilities(self.cfg))
                    review_prompt = build_plan_review_prompt(
                        self.cfg,
                        self.cfg.projects[pid],
                        task.request_text,
                        task.user_notes,
                        plan,
                        memory_context=self.memory.compose_for("plan_reviewer", pid),
                        bot_name=reviewer_cfg.display_name,
                        custom_system_prompt=reviewer_cfg.system_prompt,
                        host_capabilities=host_caps,
                        attachments=[str(p) for p in attach_paths],
                    )
                    try:
                        review_res = self.runner.run_structured(
                            task_id=task_id,
                            stage="plan-review",
                            role_cfg=reviewer_cfg,
                            prompt=review_prompt,
                            schema=PLAN_REVIEW_SCHEMA,
                            cwd=self.cfg.data_dir,
                            add_dirs=add_dirs,
                            read_only=True,
                            on_failover=self._make_failover_notifier(task, "plan_reviewer", "plan-review"),
                            on_heartbeat=self._make_heartbeat_notifier(task, "plan_reviewer", "方案交叉复核"),
                            **extra_plan_kwargs,
                        )
                    except CancelledError:
                        return self.store.get_task(task_id)  # type: ignore[return-value]
                    except Exception as exc:
                        reason = str(exc).strip() or exc.__class__.__name__
                        log.warning("Task %s plan-review failed, continuing without review: %s", task_id, reason)
                        self.store.log_event(task_id, "PLANNING", "plan_review_skipped", f"复核失败：{reason[:200]}")
                        review_record = {"status": "skipped", "reason": reason}
                    else:
                        self._record_readonly_violation(
                            task_id, "PLANNING", reviewer_cfg, review_res, plan_ro_warnings
                        )
                        review_data = review_res.data if isinstance(review_res.data, dict) else {}
                        review_status = str(review_data.get("status") or "approve").strip().lower()
                        review_summary = str(review_data.get("summary") or "").strip()
                        review_issues = [item for item in (review_data.get("issues") or []) if isinstance(item, dict)]
                        review_event_payload = dict(review_data)
                        review_event_payload["_meta"] = {
                            "cli": review_res.cli,
                            "model": review_res.model,
                            "effort": review_res.effort,
                            "duration_sec": review_res.duration_sec,
                        }
                        self.store.log_event(
                            task_id,
                            "PLANNING",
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
                        if review_status == "revise":
                            refreshed = self.store.get_task(task_id) or task
                            revise_resume_sid = refreshed.plan_session_id if role_cfg.cli == "agy" else None
                            if revise_resume_sid:
                                revise_prompt = build_plan_revision_prompt(review_data=review_data)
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
                                )
                                revise_prompt = build_plan_revision_prompt(
                                    review_data=review_data,
                                    base_plan_prompt=base_plan_prompt,
                                    previous_plan=plan,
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

            stored_plan = dict(plan)
            stored_plan.pop("review_responses", None)
            if review_record is not None:
                stored_plan["_review"] = review_record

            task = self.store.update_task(
                task_id,
                project_id=pid,
                plan_json=json.dumps(stored_plan, ensure_ascii=False),
                status="AWAITING_GO" if self.cfg.pipeline.require_plan_approval else "DEVELOPING",
                last_question=None,
            )
            plan_payload = dict(stored_plan)
            plan_payload["_meta"] = {"cli": res.cli, "model": res.model, "effort": res.effort, "duration_sec": res.duration_sec}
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
                mention_owner=self.cfg.pipeline.require_plan_approval,
                fallback_url=task_web_url(self.cfg, task_id, "plan"),
            )

        if not self.cfg.pipeline.require_plan_approval:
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

        # Dev, tests, and Audit run in parallel across isolated worktrees (even within the same project).
        # Only mirror mutations use the short _mirror_lock, and RELEASING uses the per-project _merge_lock.
        with self._task_lock(task_id):
            return self._run_delivery_locked(task_id, project, start_stage)

    def _run_delivery_locked(self, task_id: str, project: ProjectConfig, start_stage: str) -> Task:
        task = self.store.get_task(task_id)
        assert task is not None
        plan = task.plan or {}

        # Prepare or reuse isolated worktree (short mirror lock avoids git index.lock contention)
        wt_path: Path | None = Path(task.worktree_path) if task.worktree_path else None
        branch = task.branch_name
        base_sha = task.base_sha
        if not wt_path or not wt_path.exists() or not branch or not base_sha:
            try:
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
        if start_stage == "DEVELOPING" and "rebase" in (task.last_question or "").lower():
            try:
                with self._mirror_lock(project.id):
                    ensure_clean_mirror(self.cfg, project)
            except Exception:
                pass
            merge_conflict_note = (
                f"合并队列检测到与最新 `origin/{project.default_branch}` 存在代码冲突（本地 `origin/{project.default_branch}` 引用已同步至最新）。"
                f"请直接在当前工作区执行 `git merge origin/{project.default_branch}`（或 `git rebase origin/{project.default_branch}`）解决所有冲突，"
                f"完整保留主干已有新功能和本任务改动，提交解决结果并跑通全部测试命令。\n\n上次失败详情：\n{task.last_question}"
            )
        prev_commit_sha: str | None = task.head_sha
        last_incremental_diff = ""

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
                is_conflict_round = bool(merge_conflict_note)
                task = self.store.update_task(task_id, status="DEVELOPING", paused_stage=None)
                dev_role = self.cfg.role_with_preset("dev", task.preset)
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
                self.notifier.post(
                    role="dev",
                    parent_message_id=task.root_message_id,
                    text=start_text,
                    dedup_key=f"dev-start-{round_num}-{dev_start_attempt}-{task.updated_at}",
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
                        if round_num > 1 and task.last_review:
                            issues = "\n".join(f"- {i}" for i in task.last_review.get("blocking_issues", []))
                            parts.append(f"审核打回意见（第 {round_num} 轮修复，必须逐条解决）：\n{issues}")
                        if task.user_notes:
                            parts.append(f"用户最新补充：{task.user_notes[-1]['text']}")
                        if merge_conflict_note:
                            parts.append(
                                f"## 合并队列冲突自动修复（第 {round_num} 轮，必须先合入最新 origin/{project.default_branch} 并保留双方功能）\n"
                                f"{merge_conflict_note[-4000:]}"
                            )
                        if round_num > 1 and last_failed_test_output:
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
                            last_test_output=(last_failed_test_output[-4000:] if round_num > 1 else ""),
                            attachments=[str(p) for p in attach_paths],
                            merge_conflict_note=merge_conflict_note,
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
                        self.cfg, wt_path, base_sha, commit_msg
                    )
                    if commit_prev_sha and commit_prev_sha != head_sha:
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

                if self.cfg.pipeline.abort_on_identical_diff and task.last_diff_hash and diff_hash == task.last_diff_hash:
                    self._pause_for_user(
                        task_id,
                        "DEVELOPING",
                        "dev",
                        f"🛑 重复改动熔断：第 {round_num} 轮返工产出的 diff 与上一轮完全一致（原地打转），已立刻停机止损。",
                    )
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                # Independently run project tests (never trust model self-reports)
                test_report = run_project_tests(self.cfg, project, wt_path)
                last_diff_text = diff_text
                last_test_report_text = test_report.output or test_report.summary
                last_test_passed = test_report.passed

                if not test_report.passed:
                    task = self.store.update_task(
                        task_id,
                        head_sha=head_sha,
                        last_diff_hash=diff_hash,
                    )
                    self.store.log_event(
                        task_id,
                        "DEVELOPING",
                        "test_failed",
                        f"r{round_num} sha={head_sha[:8]} {test_report.summary}",
                        {"dev": last_dev_result, "tests": test_report.summary, "_meta": {"cli": dev_res.cli, "model": dev_res.model, "effort": dev_res.effort, "duration_sec": dev_res.duration_sec}},
                    )
                    if task.rework_count >= self.cfg.pipeline.max_rework:
                        self._pause_for_user(
                            task_id,
                            "DEVELOPING",
                            "dev",
                            f"🛑 已达最大返工上限（{self.cfg.pipeline.max_rework} 轮），编排器实测仍未通过。\n"
                            f"实测摘要：{test_report.summary}\n"
                            f"失败输出：\n{(test_report.output or test_report.summary)[-4000:]}",
                        )
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    new_rework = task.rework_count + 1
                    self.store.update_task(task_id, rework_count=new_rework)
                    last_failed_test_output = test_report.output or test_report.summary
                    self.notifier.post(
                        role="dev",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"⚠️ 编排器实测未通过，跳过本轮审核，直接退回开发 Bot 修复。"
                            f"（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工）\n"
                            f"- {test_report.summary}"
                        ),
                        dedup_key=f"test-failed-{round_num}-{head_sha[:8]}",
                    )
                    stage = "DEVELOPING"
                    continue

                last_failed_test_output = ""
                merge_conflict_note = ""

                # Push & open/update GitHub PR
                try:
                    pr_body = (
                        f"## DevFlow Task `{task_id}`\n\n"
                        f"**需求**：{task.request_text}\n\n"
                        f"**方案摘要**：{plan.get('summary', '')}\n\n"
                        f"**开发摘要 (r{round_num})**：{last_dev_result.get('summary', '')}\n\n"
                        f"**编排器独立测试**：{test_report.summary}\n"
                    )
                    pr_number, pr_url = push_and_upsert_pr(
                        self.cfg, project, wt_path, branch, f"[{task_id}] {plan.get('title', 'DevFlow PR')}", pr_body
                    )
                except Exception as exc:
                    self._pause_for_user(task_id, "DEVELOPING", "dev", f"推送分支或创建 PR 失败：{exc}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                task = self.store.update_task(
                    task_id,
                    head_sha=head_sha,
                    last_diff_hash=diff_hash,
                    pr_number=pr_number,
                    pr_url=pr_url,
                )
                self.store.log_event(
                    task_id,
                    "DEVELOPING",
                    "dev_done",
                    f"r{round_num} sha={head_sha[:8]} tests={test_report.passed} pr=#{pr_number}",
                    {"dev": last_dev_result, "tests": test_report.summary, "_meta": {"cli": dev_res.cli, "model": dev_res.model, "effort": dev_res.effort, "duration_sec": dev_res.duration_sec}},
                )
                done_header = (
                    f"✅ 合并冲突已解决并通过测试（第 {round_num} 轮 · `{dev_res.model}` / `{dev_res.effort}`, 耗时 {dev_res.duration_sec}s）"
                    if is_conflict_round
                    else f"✅ 第 {round_num} 轮开发完成（`{dev_res.model}` / `{dev_res.effort}`, 耗时 {dev_res.duration_sec}s）"
                )
                done_tail = "移交审计 Bot 复核冲突解决结果。" if is_conflict_round else "移交审计 Bot 独立审查。"
                self.notifier.post(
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
                )
                stage = "AUDITING"

            if stage == "AUDITING":
                round_num = max(task.dev_round, task.rework_count + 1)
                task = self.store.update_task(task_id, status="AUDITING", paused_stage=None)
                audit_role = self.cfg.role_with_preset("audit", task.preset)
                audit_ro_warnings: list[str] = []

                # If resuming directly into AUDITING after restart, reconstruct diff & test report
                if not last_diff_text and task.head_sha and base_sha:
                    _, last_diff_text, _ = commit_worktree_changes(self.cfg, wt_path, base_sha, f"{task_id}: resume")
                    tr = run_project_tests(self.cfg, project, wt_path)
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
                    )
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
                audit_data = audit_res.data
                self.store.update_task(task_id, last_review_json=json.dumps(audit_data, ensure_ascii=False))
                audit_payload = dict(audit_data)
                audit_payload["_meta"] = {"cli": audit_res.cli, "model": audit_res.model, "effort": audit_res.effort, "duration_sec": audit_res.duration_sec}
                self.store.log_event(task_id, "AUDITING", audit_data.get("status", "unknown"), audit_data.get("summary", ""), audit_payload)

                verdict = audit_data.get("status")
                if verdict in ("needs_user", "blocked"):
                    q = audit_data.get("question") or audit_data.get("summary") or "审查发现需你决策的问题。"
                    self._pause_for_user(task_id, "AUDITING", "audit", f"{q}{ro_suffix}")
                    return self.store.get_task(task_id)  # type: ignore[return-value]

                # Hard guard: never approve if independent tests failed!
                if verdict == "approved" and not last_test_passed:
                    verdict = "changes_requested"
                    audit_data["status"] = "changes_requested"
                    audit_data.setdefault("blocking_issues", []).append("编排器独立测试未通过，禁止合并。")

                if verdict == "approved":
                    notes = audit_data.get("non_blocking_notes") or []
                    note_str = ("\n- 建议（非阻塞）：" + "；".join(notes[:3])) if notes else ""
                    self.notifier.post(
                        role="audit",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"🔍 审核通过（LGTM · `{audit_res.model}` / `{audit_res.effort}`, {audit_res.duration_sec}s）\n"
                            f"- 结论：{audit_data.get('summary', '')}{note_str}{ro_suffix}\n"
                            "移交发布 Bot 合并并部署。"
                        ),
                        dedup_key=f"audit-pass-{round_num}-{(task.head_sha or '')[:8]}",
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
                self.notifier.post(
                    role="audit",
                    parent_message_id=task.root_message_id,
                    text=(
                        f"⚠️ 第 {round_num} 轮审查打回（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工）\n"
                        f"- 摘要：{audit_data.get('summary', '')}\n"
                        f"- 阻塞项：\n{issues_md}{ro_suffix}\n"
                            "退回开发 Bot 修复。"
                    ),
                    dedup_key=f"audit-reject-{round_num}-{(task.head_sha or '')[:8]}",
                )
                stage = "DEVELOPING"

            # -------- Stage 4: Release (Per-project Merge Queue + auto-rebase + auto conflict bounce-back) --------
            if stage == "RELEASING":
                merge_lock = self._merge_lock(project.id)
                if not merge_lock.acquire(blocking=False):
                    self._post_notification(
                        role="release",
                        parent_message_id=task.root_message_id,
                        text=f"⏳ `{project.id}` 正在合并/部署另一个任务，已进入合并队列等待自动完成...",
                        dedup_key=f"merge-queued-{task_id}",
                    )
                    merge_lock.acquire()
                bounce_to_dev = False
                try:
                    task = self.store.update_task(task_id, status="RELEASING", paused_stage=None)
                    assert task.head_sha and task.pr_number and task.pr_url

                    try:
                        verify_release_checkout(self.cfg, wt_path, task.head_sha, task_id, project.id)
                    except Exception as exc:
                        self._pause_for_user(task_id, "RELEASING", "release", f"发布实测验收异常：{exc}")
                        return self.store.get_task(task_id)

                    # Auto-rebase onto latest default branch if another PR merged while this task was in dev/audit
                    if wt_path and wt_path.exists() and task.branch_name:
                        try:
                            with self._mirror_lock(project.id):
                                rebased, new_sha, new_base = rebase_worktree_onto_default(
                                    self.cfg, project, wt_path, task.branch_name
                                )
                        except Exception as exc:
                            self.store.log_event(task_id, "RELEASING", "rebase_conflict", str(exc)[:300])
                            if task.rework_count >= self.cfg.pipeline.max_rework:
                                self._pause_for_user(
                                    task_id,
                                    "DEVELOPING",
                                    "release",
                                    f"🛑 合并队列自动 rebase 失败且已达返工上限（{self.cfg.pipeline.max_rework} 轮）：\n{exc}",
                                )
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            new_rework = task.rework_count + 1
                            self.store.update_task(task_id, rework_count=new_rework)
                            merge_conflict_note = (
                                f"合并队列检测到与最新 `origin/{project.default_branch}` 存在代码冲突（本地 `origin/{project.default_branch}` 引用已同步至最新）。"
                                f"请直接在当前工作区执行 `git merge origin/{project.default_branch}`（或 `git rebase origin/{project.default_branch}`）解决所有冲突，"
                                f"完整保留主干已有新功能和本任务改动，提交解决结果并跑通全部测试命令。\n\n冲突详情：\n{exc}"
                            )
                            self._post_notification(
                                role="release",
                                parent_message_id=task.root_message_id,
                                text=(
                                    f"⚠️ 合并队列检测到与最新 `{project.default_branch}` 存在冲突，"
                                    f"已自动退回开发 Bot 解决冲突并复测（第 {new_rework}/{self.cfg.pipeline.max_rework} 次返工）。"
                                ),
                                dedup_key=f"rebase-bounce-{new_rework}-{(task.head_sha or '')[:8]}",
                            )
                            stage = "DEVELOPING"
                            bounce_to_dev = True
                        if bounce_to_dev:
                            continue
                        if rebased and new_sha:
                            rebased_test = run_project_tests(self.cfg, project, wt_path)
                            last_test_passed = rebased_test.passed
                            if not rebased_test.passed:
                                self._pause_for_user(
                                    task_id,
                                    "DEVELOPING",
                                    "release",
                                    f"🛑 合并队列自动 rebase 到最新 `{project.default_branch}` 后测试未通过，已阻止合并。\n"
                                    f"实测摘要：{rebased_test.summary}\n"
                                    f"失败输出：\n{(rebased_test.output or rebased_test.summary)[-4000:]}",
                                )
                                return self.store.get_task(task_id)  # type: ignore[return-value]
                            task = self.store.update_task(task_id, head_sha=new_sha, base_sha=new_base or task.base_sha)
                            self.store.log_event(
                                task_id,
                                "RELEASING",
                                "rebased",
                                f"rebased onto {project.default_branch} ({new_sha[:8]}), tests={rebased_test.summary}",
                            )
                            self._post_notification(
                                role="release",
                                parent_message_id=task.root_message_id,
                                text=(
                                    f"🔄 合并队列已自动 rebase 至最新 `{project.default_branch}`（`{new_sha[:8]}`）"
                                    f"并复测通过：{rebased_test.summary}"
                                ),
                                dedup_key=f"rebased-{new_sha[:8]}",
                            )

                    rel_role = self.cfg.role_with_preset("release", task.preset)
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
                            audit_result=task.last_review or {},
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
                    if rel_status == "ok" and "acceptance_checks" in rel_res.data and not acceptance_checks:
                        self._pause_for_user(
                            task_id,
                            "RELEASING",
                            "release",
                            "🛑 发布前实测验收未提供任何执行证据（`acceptance_checks` 为空），已阻止盲目合并。",
                        )
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    if rel_status == "changes_requested":
                        blocking_issues = [
                            str(item).strip()
                            for item in (rel_res.data.get("blocking_issues") or [])
                            if str(item).strip()
                        ] or [
                            str(rel_res.data.get("risk_check") or rel_res.data.get("question") or "发布前实测验收未通过")
                        ]
                        issues_md = "\n".join(f"  - {i}" for i in blocking_issues)
                        acceptance_feedback = {
                            "status": "changes_requested",
                            "source": "release_acceptance",
                            "project_kind": str(rel_res.data.get("project_kind") or ""),
                            "summary": str(rel_res.data.get("risk_check") or "发布前实测验收未通过"),
                            "blocking_issues": blocking_issues,
                            "acceptance_checks": acceptance_checks,
                            "non_blocking_notes": [],
                            "question": "",
                        }
                        self.store.update_task(
                            task_id,
                            last_review_json=json.dumps(acceptance_feedback, ensure_ascii=False),
                        )
                        rel_reject_payload = dict(rel_res.data)
                        rel_reject_payload["_meta"] = {
                            "cli": rel_res.cli,
                            "model": rel_res.model,
                            "effort": rel_res.effort,
                            "duration_sec": rel_res.duration_sec,
                        }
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
                        )
                        stage = "DEVELOPING"
                        bounce_to_dev = True
                        continue

                    if rel_status != "ok":
                        q = rel_res.data.get("question") or rel_res.data.get("risk_check") or "发布核验未通过。"
                        self._pause_for_user(task_id, "RELEASING", "release", q)
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    try:
                        with self._mirror_lock(project.id):
                            merged_sha = merge_pr_locked(self.cfg, project, task.pr_number, task.head_sha)
                        deploy_summary = run_post_merge_deploy(
                            self.cfg, project, self.cfg.repos_dir / project.id, merged_sha
                        )
                    except Exception as exc:
                        self._pause_for_user(task_id, "RELEASING", "release", f"合并或部署失败：{exc}")
                        return self.store.get_task(task_id)  # type: ignore[return-value]

                    with self._mirror_lock(project.id):
                        remove_worktree(self.cfg, project, wt_path)
                    task = self.store.update_task(task_id, status="DONE", worktree_path=None, head_sha=merged_sha)
                    release_payload = dict(rel_res.data)
                    release_payload["_meta"] = {"cli": rel_res.cli, "model": rel_res.model, "effort": rel_res.effort, "duration_sec": rel_res.duration_sec}
                    self.store.log_event(task_id, "RELEASING", "done", deploy_summary, release_payload)
                    checks_line = (
                        f"\n- 实测验收：{'；'.join(acceptance_checks[:3])}"
                        if acceptance_checks
                        else ""
                    )
                    self.notifier.post(
                        role="release",
                        parent_message_id=task.root_message_id,
                        text=(
                            f"🚀 发布完成 (`{task_id}` · `{project.id}`)\n"
                            f"- PR：{task.pr_url}\n"
                            f"- 说明：{rel_res.data.get('release_note', '')}{checks_line}\n"
                            f"- 结果：{deploy_summary}"
                        ),
                        dedup_key=f"release-done-{merged_sha[:8]}",
                    )
                    try:
                        schedule_idle_reload(
                            self.cfg,
                            project,
                            task_id=task_id,
                            root_message_id=task.root_message_id,
                            merged_sha=merged_sha,
                        )
                    except Exception:
                        log.exception("Failed to schedule idle reload for %s", task_id)
                    return task
                finally:
                    merge_lock.release()

        return self.store.get_task(task_id)  # type: ignore[return-value]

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
            lines = [f"\n🔍 **交叉复核**（{meta}）：{verdict}（{len(issues)} 条意见）"]
            if summary:
                lines.append(f"  - 结论：{summary[:160]}")
            for item in issues[:3]:
                sev = str(item.get("severity") or "major")
                point = str(item.get("point") or "").strip()
                lines.append(f"  - [{sev}] {point[:120]}")
            if len(issues) > 3:
                lines.append(f"  - … 其余 {len(issues) - 3} 条详见完整方案")
            if revised:
                if responses:
                    for resp in responses[:3]:
                        lines.append(f"  - 处理：{resp[:120]}")
                else:
                    lines.append("  - 处理：总指挥已按复核意见完成 1 轮修订")
            if revise_error:
                lines.append(f"  - ⚠️ 修订失败（未复核修订）：{revise_error[:120]}")
            return "\n".join(lines)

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
        footer = (
            "\n\n👉 **请确认**：在本话题回复 `go`（或 `@supervisor go`）开始自动开发→审核→合并发布；"
            "直接回复修改意见可重出 Plan；回复 `cancel` 取消。"
            if self.cfg.pipeline.require_plan_approval
            else ""
        )
        return (
            f"📋 **方案已就绪** `{task.id}` · 项目：`{task.project_id}`（`{model}` / `{effort}`, {duration}s）\n"
            f"**标题**：{plan.get('title', '')}\n"
            f"**摘要**：{plan.get('summary', '')}\n\n"
            f"🏗 **架构说明**：{plan.get('architecture_notes', '')}\n\n"
            f"📁 **预计改动文件**：\n{files}\n\n"
            f"📝 **实施步骤**：\n{steps}\n\n"
            f"🎯 **验收标准**：\n{criteria}{risk_block}{review_block}{ro_block}{footer}"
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
        n_files = len(plan.get("files_to_change") or [])
        n_steps = len(plan.get("implementation_steps") or [])
        n_criteria = len(plan.get("acceptance_criteria") or [])
        plan_url = task_web_url(self.cfg, task.id, "plan")
        review_block = self._format_plan_review_section(plan, brief=True)
        ro_block = ("\n" + "\n".join(readonly_warnings)) if readonly_warnings else ""
        footer = (
            "👉 回复 `go` 开始自动开发→审核→合并发布；直接回复修改意见可修订方案；回复 `cancel` 取消。"
            if self.cfg.pipeline.require_plan_approval
            else ""
        )
        return (
            f"📋 **方案已就绪** `{task.id}` · 项目：`{task.project_id}`（`{model}` / `{effort}`, {duration:.1f}s）\n"
            f"**标题**：{title}\n"
            f"**概览**：预计改动 {n_files} 个文件、{n_steps} 个实施步骤、{n_criteria} 项验收标准"
            f"{review_block}{ro_block}\n"
            f"🔗 **查看完整方案**：[点击在 Web 控制台查看完整 Plan]({plan_url})\n"
            f"本地文件：`logs/{task.id}/plan.md`\n\n"
            f"{footer}"
        )

    def _format_task_brief(self, t: Task) -> str:
        pr_part = f" | PR: {t.pr_url}" if t.pr_url else ""
        q_part = f"\n  待确认：{t.last_question[:120]}" if t.status == "NEEDS_USER" and t.last_question else ""
        return f"- `{t.id}` [{t.status}] `{t.project_id or '?'}` · {t.request_text[:50]}{pr_part}{q_part}"

    def _reply_status(self, parent_message_id: str) -> None:
        tasks = self.store.list_tasks(limit=8)
        body = "\n".join(self._format_task_brief(t) for t in tasks) if tasks else "暂无历史任务。"
        self.notifier.post(
            role="supervisor",
            parent_message_id=parent_message_id,
            text=f"📊 **DevFlow 最近任务**\n{body}",
            dedup_key=f"list-{parent_message_id}",
        )

    def _reply_help(self, parent_message_id: str) -> None:
        self.notifier.post(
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
