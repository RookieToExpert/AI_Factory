"""Declarative workflow registry and validation helpers."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from .config_io import SkipWrite, update_config_yaml

VALID_STEP_KINDS = frozenset({"agent_readonly", "agent_code", "test_gate", "human_gate", "pr_merge", "deploy_hook"})
EXECUTABLE_WORKFLOWS = frozenset({"standard_delivery"})


def workflow_execution_status(wf_id: str | None, registry: dict[str, "WorkflowConfig"] | None = None) -> str:
    """Classify a workflow ID as 'executable', 'restricted', or 'unknown'."""
    wid = str(wf_id or "").strip() or "standard_delivery"
    reg = default_workflows() if not registry else registry
    if wid not in reg:
        return "unknown"
    if wid in EXECUTABLE_WORKFLOWS:
        return "executable"
    return "restricted"


def workflow_execution_label(status: str) -> str:
    if status == "executable":
        return "当前执行链路"
    if status == "unknown":
        return "未知工作流（未接入自动交付）"
    return "规划/受限（未接入自动交付）"


def workflow_block_reason(project: Any, registry: dict[str, "WorkflowConfig"] | None = None) -> str | None:
    """Return a Chinese blocking reason when project's default_workflow cannot be executed automatically."""
    wf_id = str(getattr(project, "default_workflow", "") or "standard_delivery").strip()
    status = workflow_execution_status(wf_id, registry)
    if status == "executable":
        return None
    pid = str(getattr(project, "id", "") or "unknown")
    if status == "unknown":
        return (
            f"⛔ 项目 `{pid}` 配置的默认工作流 `{wf_id}` 未在系统中注册（未知工作流），"
            "已暂停执行且不会创建 worktree、改动代码或合并 PR。"
            "请在 Web 控制台「项目管理」或 `config.yaml` 中将该项目的 `default_workflow` 切换为 `standard_delivery`，"
            "完成后回复 `retry` 继续，或回复 `cancel` 终止。"
        )
    return (
        f"⛔ 项目 `{pid}` 当前配置的默认工作流 `{wf_id}` 属于「规划/受限（未接入自动交付）」工作流"
        "（当前自动交付引擎仅可执行 `standard_delivery`），已暂停执行以避免静默按标准交付流程改动代码与合并 PR。"
        "如需执行自动交付，请在 Web 控制台「项目管理」或 `config.yaml` 中将 `default_workflow` 切换为 `standard_delivery`，"
        "然后回复 `retry` 继续，或回复 `cancel` 终止。"
    )


@dataclass(frozen=True)
class WorkflowStep:
    id: str
    kind: str
    bot_id: str | None = None
    description: str = ""
    max_loops: int = 0
    on_reject: str | None = None


@dataclass(frozen=True)
class WorkflowConfig:
    id: str
    name: str
    description: str
    steps: tuple[WorkflowStep, ...]
    builtin: bool = False


def _step(i, kind, bot=None, **kw):
    return WorkflowStep(i, kind, bot, **kw)


def default_workflows() -> dict[str, WorkflowConfig]:
    return {
        "standard_delivery": WorkflowConfig("standard_delivery", "Standard delivery", "Plan, implement, review, merge and deploy", (
            _step("plan", "agent_readonly", "supervisor"), _step("approve", "human_gate"), _step("implement", "agent_code", "dev"),
            _step("test", "test_gate"), _step("review", "agent_readonly", "audit", max_loops=2, on_reject="implement"),
            _step("merge", "pr_merge", "release"), _step("deploy", "deploy_hook")), True),
        "quick_fix": WorkflowConfig("quick_fix", "Quick fix", "Implement, test, merge and deploy", (
            _step("implement", "agent_code", "dev"), _step("test", "test_gate"), _step("merge", "pr_merge", "release"), _step("deploy", "deploy_hook")), True),
        "readonly_audit": WorkflowConfig("readonly_audit", "Read-only audit", "Analyze and review without changes", (
            _step("analyze", "agent_readonly", "supervisor"), _step("review", "agent_readonly", "audit")), True),
    }


def _from_raw(wid: str, raw: dict[str, Any], builtin=False) -> WorkflowConfig:
    steps = tuple(WorkflowStep(str(s["id"]), str(s["kind"]), s.get("bot_id"), str(s.get("description", "")), int(s.get("max_loops", 0)), s.get("on_reject")) for s in raw.get("steps", []))
    return WorkflowConfig(wid, str(raw.get("name", wid)), str(raw.get("description", "")), steps, builtin)


def load_workflows(raw_workflows: dict | None) -> dict[str, WorkflowConfig]:
    out = default_workflows()
    for wid, raw in (raw_workflows or {}).items():
        if isinstance(raw, dict):
            out[str(wid)] = _from_raw(str(wid), raw, False)
    return out


def validate_workflow_payload(wf_id: str, payload: dict[str, Any], known_bot_ids) -> None:
    if not re.fullmatch(r"^[a-z0-9][a-z0-9_-]{0,63}$", wf_id):
        raise ValueError("invalid workflow id")
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps must be a non-empty list")
    ids = []
    for s in steps:
        if not isinstance(s, dict) or not re.fullmatch(r"^[a-zA-Z0-9_-]{1,64}$", str(s.get("id", ""))):
            raise ValueError("invalid step id")
        sid, kind = str(s["id"]), str(s.get("kind", ""))
        if sid in ids:
            raise ValueError("duplicate step id")
        ids.append(sid)
        if kind not in VALID_STEP_KINDS:
            raise ValueError("invalid step kind")
        if kind.startswith("agent_") and s.get("bot_id") not in set(known_bot_ids):
            raise ValueError("unknown bot_id")
        if int(s.get("max_loops", 0)) < 0:
            raise ValueError("invalid max_loops")
    for s in steps:
        if s.get("on_reject") and s["on_reject"] not in ids:
            raise ValueError("invalid on_reject")


def save_workflow(cfg_path: Path, wf_id: str, payload: dict[str, Any], known_bot_ids) -> dict[str, Any]:
    validate_workflow_payload(wf_id, payload, known_bot_ids)

    def _mutate(raw: dict[str, Any]) -> dict[str, Any]:
        workflows = raw.setdefault("workflows", {})
        if not isinstance(workflows, dict):
            raise ValueError("workflows must be a mapping")
        entry = {
            "name": str(payload.get("name", wf_id)),
            "description": str(payload.get("description", "")),
            "steps": payload["steps"],
        }
        workflows[wf_id] = entry
        return {"id": wf_id, **entry, "builtin": False}

    return update_config_yaml(cfg_path, _mutate)


def delete_workflow(cfg_path: Path, wf_id: str) -> bool:
    def _mutate(raw: dict[str, Any]) -> bool:
        workflows = raw.setdefault("workflows", {})
        if not isinstance(workflows, dict):
            raise ValueError("workflows must be a mapping")
        if wf_id in default_workflows() and wf_id not in workflows:
            raise ValueError("cannot delete built-in workflow")
        if wf_id not in workflows:
            raise SkipWrite(False)
        del workflows[wf_id]
        return True

    return update_config_yaml(cfg_path, _mutate)
