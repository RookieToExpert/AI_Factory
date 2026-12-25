"""Validated project/role configuration administration."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
import yaml

from .config import (
    AppConfig,
    DEFAULT_ISSUE_IGNORE_LABELS,
    DEFAULT_ISSUE_LABELS,
    DEFAULT_ISSUE_TITLE_PREFIX,
    GitHubIssuesConfig,
    load_config,
)
from .runners import build_subprocess_env
from .git_ops import ensure_clean_mirror
from .release import normalize_project_release_and_deploy, validate_release_config_dict

_PID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
_REPO = re.compile(r"^[^/\s]+/[^/\s]+$")
_BOT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")


def _atomic_yaml(path: Path, raw: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)


def _raw(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("config must be a mapping")
    return data


def _validate_github_issues(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("invalid github_issues")

    def _norm_str_list(key: str, default: tuple[str, ...]) -> list[str]:
        if key not in raw or raw[key] is None:
            return list(default)
        val = raw[key]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"invalid github_issues.{key}")
        seen: set[str] = set()
        out: list[str] = []
        for item in val:
            s = item.strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out

    enabled = bool(raw.get("enabled", False))
    labels = _norm_str_list("labels", DEFAULT_ISSUE_LABELS)
    ignore_labels = _norm_str_list("ignore_labels", DEFAULT_ISSUE_IGNORE_LABELS)
    allowed_authors = _norm_str_list("allowed_authors", ())
    if "title_prefix" in raw and raw["title_prefix"] is not None:
        if not isinstance(raw["title_prefix"], str):
            raise ValueError("invalid github_issues.title_prefix")
        title_prefix = raw["title_prefix"].strip()
    else:
        title_prefix = DEFAULT_ISSUE_TITLE_PREFIX

    try:
        poll_interval_sec = int(raw.get("poll_interval_sec", 300))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid github_issues.poll_interval_sec") from exc
    if poll_interval_sec < 30:
        raise ValueError("github_issues.poll_interval_sec must be >= 30")

    require_approval = bool(raw.get("require_approval", True))
    auto_close = bool(raw.get("auto_close", True))
    comment_on_issue = bool(raw.get("comment_on_issue", True))

    if enabled and not labels and not title_prefix:
        raise ValueError("开启 GitHub Issues 同步时，labels 与 title_prefix 至少需填写一项")

    return {
        "enabled": enabled,
        "labels": labels,
        "title_prefix": title_prefix,
        "ignore_labels": ignore_labels,
        "allowed_authors": allowed_authors,
        "poll_interval_sec": poll_interval_sec,
        "require_approval": require_approval,
        "auto_close": auto_close,
        "comment_on_issue": comment_on_issue,
    }


def save_project(cfg_path: Path, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _PID.fullmatch(project_id): raise ValueError("invalid project_id")
    repo = str(payload.get("repository", ""))
    if not _REPO.fullmatch(repo): raise ValueError("invalid repository")
    aliases = payload.get("aliases", [project_id])
    if not isinstance(aliases, list) or not all(isinstance(x, str) for x in aliases): raise ValueError("invalid aliases")
    commands = payload.get("test_commands", [])
    if not isinstance(commands, list) or not all(isinstance(c, list) and all(isinstance(x, str) for x in c) for c in commands): raise ValueError("invalid test_commands")
    setup_commands = payload.get("setup_commands", [])
    if not isinstance(setup_commands, list) or not all(
        isinstance(c, list) and all(isinstance(x, str) for x in c) for c in setup_commands
    ):
        raise ValueError("invalid setup_commands")
    shared_links = payload.get("shared_links", [])
    if not isinstance(shared_links, list):
        raise ValueError("invalid shared_links")
    normalized_links: list[dict[str, str]] = []
    for link in shared_links:
        if not isinstance(link, dict) or not isinstance(link.get("source"), str) or not link.get("source", "").strip():
            raise ValueError("invalid shared_links")
        target = link.get("target")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("invalid shared_links target")
        target_path = Path(target)
        if not target_path.parts or target_path.is_absolute() or ".." in target_path.parts:
            raise ValueError("shared_links target must be a safe relative path")
        normalized_links.append({"source": link["source"], "target": target})
    sensitive_paths = payload.get("sensitive_paths", [])
    if not isinstance(sensitive_paths, list) or not all(isinstance(x, str) for x in sensitive_paths):
        raise ValueError("invalid sensitive_paths")
    normalized_sensitive_paths = [x.strip() for x in sensitive_paths if x.strip()]
    raw = _raw(cfg_path)
    existing = raw.get("projects", {}).get(project_id, {}) or {}
    item: dict[str, Any] = {
        "label": str(payload.get("label", project_id)),
        "aliases": aliases,
        "repository": repo,
        "default_branch": str(payload.get("default_branch", "main")),
        "stack": str(payload.get("stack", "")),
        "description": str(payload.get("description", "")),
        "test_commands": commands,
        "default_workflow": str(payload.get("default_workflow", "standard_delivery")),
    }
    has_payload_release = "release" in payload and payload["release"] is not None
    existing_release = existing.get("release") if isinstance(existing.get("release"), dict) and existing["release"].get("recipes") else None
    if has_payload_release:
        validated_release = validate_release_config_dict(payload["release"])
        item["release"] = validated_release
        # When `release` is provided, it is the single source of truth; ignore `deploy`.
    elif existing_release is not None:
        # Preserve existing release recipes when legacy callers/forms only submit `deploy`.
        item["release"] = existing_release
    else:
        deploy = payload.get("deploy", {"type": "none"})
        if not isinstance(deploy, dict) or not isinstance(deploy.get("type", "none"), str):
            raise ValueError("invalid deploy")
        item["deploy"] = {**deploy, "type": deploy.get("type", "none")}
    if "setup_commands" in payload or setup_commands:
        item["setup_commands"] = setup_commands
    elif "setup_commands" in existing:
        item["setup_commands"] = existing["setup_commands"]
    if "shared_links" in payload or normalized_links:
        item["shared_links"] = normalized_links
    elif "shared_links" in existing:
        item["shared_links"] = existing["shared_links"]
    if "sensitive_paths" in payload or normalized_sensitive_paths:
        item["sensitive_paths"] = normalized_sensitive_paths
    elif "sensitive_paths" in existing:
        item["sensitive_paths"] = existing["sensitive_paths"]
    if "github_issues" in payload and payload["github_issues"] is not None:
        item["github_issues"] = _validate_github_issues(payload["github_issues"])
    elif "github_issues" in existing:
        item["github_issues"] = existing["github_issues"]
    raw.setdefault("projects", {})[project_id] = item; _atomic_yaml(cfg_path, raw)
    norm_release, compat_deploy, has_explicit = normalize_project_release_and_deploy(
        item.get("release"),
        item.get("deploy"),
    )
    return {
        "id": project_id,
        **item,
        "deploy": compat_deploy,
        "release": norm_release,
        "has_explicit_release": has_explicit,
        "setup_commands": item.get("setup_commands", []),
        "shared_links": item.get("shared_links", []),
        "sensitive_paths": item.get("sensitive_paths", []),
        "github_issues": item.get("github_issues", GitHubIssuesConfig().to_dict()),
    }


def delete_project(cfg_path: Path, project_id: str) -> bool:
    raw = _raw(cfg_path); projects = raw.setdefault("projects", {})
    if project_id not in projects: return False
    del projects[project_id]; _atomic_yaml(cfg_path, raw); return True


def save_project_release(cfg_path: Path, project_id: str, release_dict: dict[str, Any]) -> dict[str, Any]:
    """Atomically update only a project's `release` config while preserving all other project fields."""
    raw = _raw(cfg_path)
    projects = raw.get("projects") or {}
    if project_id not in projects or not isinstance(projects[project_id], dict):
        raise KeyError(f"project not found: {project_id}")
    existing = projects[project_id]
    validated_release = validate_release_config_dict(release_dict)
    payload: dict[str, Any] = {
        "label": existing.get("label", project_id),
        "aliases": existing.get("aliases", [project_id]),
        "repository": existing.get("repository", ""),
        "default_branch": existing.get("default_branch", "main"),
        "stack": existing.get("stack", ""),
        "description": existing.get("description", ""),
        "test_commands": existing.get("test_commands", []),
        "default_workflow": existing.get("default_workflow", "standard_delivery"),
        "release": validated_release,
    }
    for opt_key in ("setup_commands", "shared_links", "sensitive_paths", "github_issues"):
        if opt_key in existing:
            payload[opt_key] = existing[opt_key]
    return save_project(cfg_path, project_id, payload)


def save_bot_config(cfg_path: Path, bot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _BOT_ID.fullmatch(bot_id): raise ValueError("invalid bot_id")
    cli = str(payload.get("cli", ""))
    if cli not in {"agy", "codex", "claude"}: raise ValueError("invalid cli")
    mode = str(payload.get("mode", "workspace_write" if bot_id in {"dev", "release"} else "read_only"))
    if mode not in {"read_only", "workspace_write"}: raise ValueError("invalid mode")
    item = {"cli": cli, "model": str(payload.get("model", "")), "effort": str(payload.get("effort", "medium")),
            "timeout_sec": int(payload.get("timeout_sec", 1200)), "idle_timeout_sec": int(payload.get("idle_timeout_sec", 180)),
            "heartbeat_sec": int(payload.get("heartbeat_sec", 180)), "fallback": payload.get("fallback", []), "name": str(payload.get("name", "")), "description": str(payload.get("description", "")), "system_prompt": str(payload.get("system_prompt", "")), "mode": mode}
    if not isinstance(item["fallback"], list): raise ValueError("invalid fallback")
    if not item["model"] or item["timeout_sec"] <= 0 or item["idle_timeout_sec"] <= 0 or item["heartbeat_sec"] <= 0: raise ValueError("invalid role values")
    for fallback in item["fallback"]:
        if not isinstance(fallback, dict) or fallback.get("cli") not in {"agy", "codex", "claude"} or not fallback.get("model"): raise ValueError("invalid fallback")
    raw = _raw(cfg_path); raw.setdefault("roles", {})[bot_id] = item
    env_file = payload.get("feishu_env_file")
    if env_file:
        raw.setdefault("feishu", {}).setdefault("bots", {})[bot_id] = {"name": item["name"] or bot_id, "env_file": str(env_file)}
    _atomic_yaml(cfg_path, raw); return {"id": bot_id, "role": bot_id, **item}

def save_role_config(cfg_path: Path, role: str, payload: dict[str, Any]) -> dict[str, Any]:
    return save_bot_config(cfg_path, role, payload)

def delete_bot_config(cfg_path: Path, bot_id: str) -> bool:
    if bot_id == "supervisor": raise ValueError("cannot delete supervisor")
    raw = _raw(cfg_path); roles = raw.setdefault("roles", {})
    if bot_id not in roles: return False
    from .workflows import load_workflows
    for wf in load_workflows(raw.get("workflows")).values():
        for step in wf.steps:
            if step.bot_id == bot_id: raise ValueError("bot is referenced by workflow")
    del roles[bot_id]
    if bot_id in (raw.get("feishu", {}).get("bots", {}) or {}): del raw["feishu"]["bots"][bot_id]
    _atomic_yaml(cfg_path, raw); return True


def reload_config_into(orch, cfg_path: Path) -> AppConfig:
    new_cfg = load_config(cfg_path)
    orch.cfg = new_cfg
    orch.runner.cfg = new_cfg
    if hasattr(getattr(orch, "notifier", None), "cfg"):
        orch.notifier.cfg = new_cfg.feishu
        if hasattr(orch.notifier, "_bots"):
            from .feishu import BotSender
            orch.notifier._bots = {role: BotSender(bot) for role, bot in new_cfg.feishu.bots.items()}
    for pid in new_cfg.projects:
        orch._project_locks.setdefault(pid, __import__("threading").Lock())
        if hasattr(orch, "_release_locks"):
            orch._release_locks.setdefault(pid, __import__("threading").Lock())
    if hasattr(orch, "memory"):
        from .memory import MemoryStore
        orch.memory = MemoryStore(new_cfg.memory_dir, new_cfg.repos_dir)
    return new_cfg


def probe_github_repo(cfg: AppConfig, repo_input: str) -> dict[str, Any]:
    value = repo_input.strip().removeprefix("https://github.com/").removeprefix("http://github.com/").rstrip("/")
    value = value[:-4] if value.endswith(".git") else value
    if not _REPO.fullmatch(value): raise ValueError("repository must be owner/repo")
    data: dict[str, Any] = {}
    try:
        proc = subprocess.run(["gh", "repo", "view", value, "--json", "name,nameWithOwner,description,defaultBranchRef"], env=build_subprocess_env(cfg), text=True, capture_output=True, check=True, timeout=30)
        data = json.loads(proc.stdout)
    except Exception:
        data = {"name": value.split("/", 1)[1], "nameWithOwner": value, "description": "", "defaultBranchRef": {"name": "main"}}
    suggested = re.sub(r"[^a-z0-9_-]+", "-", str(data.get("name", value.split("/")[-1])).lower()).strip("-") or "project"
    project = cfg.repos_dir / suggested
    try:
        project = ensure_clean_mirror(cfg, type("P", (), {"id": suggested, "repository": value, "default_branch": ((data.get("defaultBranchRef") or {}).get("name") or "main")})())
    except Exception:
        project.mkdir(parents=True, exist_ok=True)
    files = {p.name for p in project.iterdir()} if project.is_dir() else set()
    env_path = build_subprocess_env(cfg).get("PATH", "")
    import shutil
    tests: list[list[str]] = []; setup_commands: list[list[str]] = []; stacks: list[str] = []
    if "go.mod" in files: stacks.append("Go"); tests.append(["go", "test", "-mod=readonly", "./..."])
    if "Package.swift" in files: stacks.append("Swift"); tests.append(["swift", "test"])
    if "Makefile" in files and "test:" in (project / "Makefile").read_text(errors="ignore"): tests.append(["make", "test"])
    if "pyproject.toml" in files or "requirements.txt" in files:
        stacks.append("Python")
        if shutil.which("uv", path=env_path) and "pyproject.toml" in files:
            setup_commands.append(["uv", "sync"])
            tests.append(["uv", "run", "pytest", "-v"])
        elif shutil.which("pytest", path=env_path):
            tests.append(["pytest", "-v"])
        else:
            setup_commands.append(["python3", "-m", "venv", ".venv"])
            if "pyproject.toml" in files:
                setup_commands.append([".venv/bin/pip", "install", "-q", "-e", ".", "pytest"])
            else:
                setup_commands.append([".venv/bin/pip", "install", "-q", "-r", "requirements.txt", "pytest"])
            tests.append([".venv/bin/pytest", "-v"])
    if "package.json" in files:
        stacks.append("JavaScript")
        try:
            if "test" in (json.loads((project / "package.json").read_text()).get("scripts") or {}):
                setup_commands.append(["npm", "ci"] if "package-lock.json" in files else ["npm", "install"])
                tests.append(["npm", "test"])
        except Exception: pass
    return {"id": suggested, "label": data.get("name", suggested), "aliases": [suggested], "repository": value,
            "default_branch": ((data.get("defaultBranchRef") or {}).get("name") or "main"), "stack": " / ".join(stacks),
            "description": data.get("description") or "", "test_commands": tests, "setup_commands": setup_commands,
            "shared_links": [], "sensitive_paths": [], "deploy": {"type": "none"}}
