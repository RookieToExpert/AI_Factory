"""Declarative workflow registry and validation helpers."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os
import re
import yaml

VALID_STEP_KINDS = frozenset({"agent_readonly", "agent_code", "test_gate", "human_gate", "pr_merge", "deploy_hook"})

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

def _step(i, kind, bot=None, **kw): return WorkflowStep(i, kind, bot, **kw)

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
        if isinstance(raw, dict): out[str(wid)] = _from_raw(str(wid), raw, False)
    return out

def validate_workflow_payload(wf_id: str, payload: dict[str, Any], known_bot_ids) -> None:
    if not re.fullmatch(r"^[a-z0-9][a-z0-9_-]{0,63}$", wf_id): raise ValueError("invalid workflow id")
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps: raise ValueError("steps must be a non-empty list")
    ids = []
    for s in steps:
        if not isinstance(s, dict) or not re.fullmatch(r"^[a-zA-Z0-9_-]{1,64}$", str(s.get("id", ""))): raise ValueError("invalid step id")
        sid, kind = str(s["id"]), str(s.get("kind", ""))
        if sid in ids: raise ValueError("duplicate step id")
        ids.append(sid)
        if kind not in VALID_STEP_KINDS: raise ValueError("invalid step kind")
        if kind.startswith("agent_") and s.get("bot_id") not in set(known_bot_ids): raise ValueError("unknown bot_id")
        if int(s.get("max_loops", 0)) < 0: raise ValueError("invalid max_loops")
    for s in steps:
        if s.get("on_reject") and s["on_reject"] not in ids: raise ValueError("invalid on_reject")

def save_workflow(cfg_path: Path, wf_id: str, payload: dict[str, Any], known_bot_ids) -> dict[str, Any]:
    validate_workflow_payload(wf_id, payload, known_bot_ids)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    raw.setdefault("workflows", {})[wf_id] = {"name": str(payload.get("name", wf_id)), "description": str(payload.get("description", "")), "steps": payload["steps"]}
    tmp = cfg_path.with_name(f".{cfg_path.name}.{os.getpid()}.tmp"); tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8"); os.replace(tmp, cfg_path)
    return {"id": wf_id, **raw["workflows"][wf_id], "builtin": False}

def delete_workflow(cfg_path: Path, wf_id: str) -> bool:
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}; workflows = raw.setdefault("workflows", {})
    if wf_id in default_workflows() and wf_id not in workflows: raise ValueError("cannot delete built-in workflow")
    if wf_id not in workflows: return False
    del workflows[wf_id]
    tmp = cfg_path.with_name(f".{cfg_path.name}.{os.getpid()}.tmp"); tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8"); os.replace(tmp, cfg_path)
    return True
