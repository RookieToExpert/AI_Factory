"""Validated project/role configuration administration."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .config import (
    AppConfig,
    DEFAULT_ISSUE_IGNORE_LABELS,
    DEFAULT_ISSUE_LABELS,
    DEFAULT_ISSUE_TITLE_PREFIX,
    GitHubIssuesConfig,
    effective_access,
    is_access_conflict,
    load_config,
    required_access_for_role,
)
from .config_io import SkipWrite, update_config_yaml
from .git_ops import ensure_clean_mirror
from .release import normalize_project_release_and_deploy, validate_release_config_dict
from .runners import build_subprocess_env

_PID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
_REPO = re.compile(r"^[^/\s]+/[^/\s]+$")
_BOT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
_DIGITS = re.compile(r"^\d+$")

_VALID_CLIS = frozenset({"agy", "codex", "claude"})
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_VALID_MODES = frozenset({"read_only", "workspace_write"})
_ROLE_NUM_KEYS = ("timeout_sec", "idle_timeout_sec", "heartbeat_sec")
_ROLE_OPT_STR_KEYS = ("name", "description", "system_prompt", "service_tier")


def _validate_cli(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid cli")
    cli = value.strip()
    if cli not in _VALID_CLIS:
        raise ValueError("invalid cli")
    return cli


def _validate_effort(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid effort")
    effort = value.strip()
    if effort not in _VALID_EFFORTS:
        raise ValueError("invalid effort")
    return effort


def _validate_model(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid model")
    model = value.strip()
    if not model or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise ValueError("invalid model")
    return model


def _validate_mode(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid mode")
    mode = value.strip()
    if mode not in _VALID_MODES:
        raise ValueError("invalid mode")
    return mode


def _validate_pos_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid {field}")
    if isinstance(value, int):
        num = value
    elif isinstance(value, str):
        s = value.strip()
        if not _DIGITS.fullmatch(s):
            raise ValueError(f"invalid {field}")
        num = int(s)
    else:
        raise ValueError(f"invalid {field}")
    if num <= 0:
        raise ValueError(f"invalid {field}")
    return num


def _validate_non_neg_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid {field}")
    if isinstance(value, int):
        num = value
    elif isinstance(value, str):
        s = value.strip()
        if not _DIGITS.fullmatch(s):
            raise ValueError(f"invalid {field}")
        num = int(s)
    else:
        raise ValueError(f"invalid {field}")
    if num < 0:
        raise ValueError(f"invalid {field}")
    return num


def _validate_argv_commands(value: Any, field: str) -> list[list[str]]:
    if not isinstance(value, list):
        raise ValueError(f"invalid {field}")
    out: list[list[str]] = []
    for cmd in value:
        if not isinstance(cmd, list) or len(cmd) == 0 or not all(isinstance(x, str) for x in cmd):
            raise ValueError(f"invalid {field}")
        out.append(list(cmd))
    return out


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


def _build_project_item(existing: dict[str, Any], project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _PID.fullmatch(project_id):
        raise ValueError("invalid project_id")
    if not isinstance(payload, dict):
        raise ValueError("invalid project payload")
    repo = str(payload.get("repository", ""))
    if not _REPO.fullmatch(repo):
        raise ValueError("invalid repository")
    aliases = payload.get("aliases", [project_id])
    if not isinstance(aliases, list) or not all(isinstance(x, str) for x in aliases):
        raise ValueError("invalid aliases")
    commands = _validate_argv_commands(payload.get("test_commands", []), "test_commands")
    setup_commands = _validate_argv_commands(payload.get("setup_commands", []), "setup_commands")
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

    raw_clear = payload.get("clear_release", False)
    if raw_clear is None:
        clear_release = False
    elif not isinstance(raw_clear, bool):
        raise ValueError("invalid clear_release")
    else:
        clear_release = raw_clear

    raw_release = payload.get("release")
    has_nonempty_release = (
        "release" in payload
        and raw_release is not None
        and raw_release != {}
        and raw_release != ""
    )
    if clear_release and has_nonempty_release:
        raise ValueError("clear_release cannot be combined with non-empty release")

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
    has_payload_release = "release" in payload and raw_release is not None
    existing_release = (
        existing.get("release")
        if isinstance(existing.get("release"), dict) and existing["release"].get("recipes")
        else None
    )
    if clear_release:
        deploy = payload.get("deploy")
        if deploy is None:
            deploy = {"type": "none"}
        if not isinstance(deploy, dict) or not isinstance(deploy.get("type", "none"), str):
            raise ValueError("invalid deploy")
        item["deploy"] = {**deploy, "type": deploy.get("type", "none")}
    elif has_payload_release:
        validated_release = validate_release_config_dict(raw_release)
        item["release"] = validated_release
        # When `release` is provided, it is the single source of truth; ignore `deploy`.
    elif existing_release is not None:
        # Preserve existing release recipes when legacy callers/forms only submit `deploy`.
        item["release"] = copy.deepcopy(existing_release)
    else:
        deploy = payload.get("deploy", {"type": "none"})
        if deploy is None:
            deploy = {"type": "none"}
        if not isinstance(deploy, dict) or not isinstance(deploy.get("type", "none"), str):
            raise ValueError("invalid deploy")
        item["deploy"] = {**deploy, "type": deploy.get("type", "none")}

    if "setup_commands" in payload or setup_commands:
        item["setup_commands"] = setup_commands
    elif "setup_commands" in existing:
        item["setup_commands"] = copy.deepcopy(existing["setup_commands"])
    if "shared_links" in payload or normalized_links:
        item["shared_links"] = normalized_links
    elif "shared_links" in existing:
        item["shared_links"] = copy.deepcopy(existing["shared_links"])
    if "sensitive_paths" in payload or normalized_sensitive_paths:
        item["sensitive_paths"] = normalized_sensitive_paths
    elif "sensitive_paths" in existing:
        item["sensitive_paths"] = copy.deepcopy(existing["sensitive_paths"])
    if "github_issues" in payload and payload["github_issues"] is not None:
        item["github_issues"] = _validate_github_issues(payload["github_issues"])
    elif "github_issues" in existing:
        item["github_issues"] = copy.deepcopy(existing["github_issues"])
    if "max_dev_concurrency" in payload:
        raw_conc = payload["max_dev_concurrency"]
        if raw_conc is None or (isinstance(raw_conc, str) and not raw_conc.strip()):
            item["max_dev_concurrency"] = 0
        else:
            item["max_dev_concurrency"] = _validate_non_neg_int(raw_conc, "max_dev_concurrency")
    elif "max_dev_concurrency" in existing:
        item["max_dev_concurrency"] = _validate_non_neg_int(existing["max_dev_concurrency"], "max_dev_concurrency")
    return item


def _format_project_response(project_id: str, item: dict[str, Any]) -> dict[str, Any]:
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
        "max_dev_concurrency": int(item.get("max_dev_concurrency", 0) or 0),
    }


def save_project(cfg_path: Path, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _PID.fullmatch(project_id):
        raise ValueError("invalid project_id")

    def _mutate(raw: dict[str, Any]) -> dict[str, Any]:
        projects = raw.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise ValueError("projects must be a mapping")
        existing = projects.get(project_id) or {}
        if not isinstance(existing, dict):
            existing = {}
        item = _build_project_item(existing, project_id, payload)
        projects[project_id] = item
        return _format_project_response(project_id, item)

    return update_config_yaml(cfg_path, _mutate)


def delete_project(cfg_path: Path, project_id: str) -> bool:
    def _mutate(raw: dict[str, Any]) -> bool:
        projects = raw.setdefault("projects", {})
        if not isinstance(projects, dict) or project_id not in projects:
            raise SkipWrite(False)
        del projects[project_id]
        return True

    return update_config_yaml(cfg_path, _mutate)


def save_project_release(cfg_path: Path, project_id: str, release_dict: dict[str, Any]) -> dict[str, Any]:
    """Atomically update only a project's `release` config while preserving all other project fields."""
    validated_release = validate_release_config_dict(release_dict)

    def _mutate(raw: dict[str, Any]) -> dict[str, Any]:
        projects = raw.get("projects") or {}
        if not isinstance(projects, dict) or project_id not in projects or not isinstance(projects[project_id], dict):
            raise KeyError(f"project not found: {project_id}")
        existing = projects[project_id]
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
        for opt_key in ("setup_commands", "shared_links", "sensitive_paths", "github_issues", "max_dev_concurrency"):
            if opt_key in existing:
                payload[opt_key] = existing[opt_key]
        item = _build_project_item(existing, project_id, payload)
        projects[project_id] = item
        return _format_project_response(project_id, item)

    return update_config_yaml(cfg_path, _mutate)


def _merge_fallback_list(
    fb_payload: Any,
    existing_fallbacks: Any,
) -> list[dict[str, Any]] | None:
    if fb_payload is None:
        return None
    if not isinstance(fb_payload, list):
        raise ValueError("invalid fallback")
    if not fb_payload:
        return []

    existing_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if isinstance(existing_fallbacks, list):
        for entry in existing_fallbacks:
            if not isinstance(entry, dict):
                continue
            key = (str(entry.get("cli", "")).strip(), str(entry.get("model", "")).strip())
            existing_buckets.setdefault(key, []).append(entry)

    out: list[dict[str, Any]] = []
    for fb in fb_payload:
        if not isinstance(fb, dict):
            raise ValueError("invalid fallback")
        fb_cli = _validate_cli(fb.get("cli"))
        fb_model = _validate_model(fb.get("model"))
        if "effort" not in fb:
            raise ValueError("invalid fallback: effort is required")
        fb_effort = _validate_effort(fb.get("effort"))

        bucket = existing_buckets.get((fb_cli, fb_model))
        matched = bucket.pop(0) if bucket else None
        new_fb: dict[str, Any] = copy.deepcopy(matched) if isinstance(matched, dict) else {}
        new_fb["cli"] = fb_cli
        new_fb["model"] = fb_model
        new_fb["effort"] = fb_effort

        for num_key in _ROLE_NUM_KEYS:
            if num_key in fb:
                if fb[num_key] is None:
                    new_fb.pop(num_key, None)
                else:
                    new_fb[num_key] = _validate_pos_int(fb[num_key], f"fallback.{num_key}")

        for str_key in _ROLE_OPT_STR_KEYS:
            if str_key in fb:
                val = fb[str_key]
                if val is None:
                    new_fb.pop(str_key, None)
                elif not isinstance(val, str):
                    raise ValueError(f"invalid fallback.{str_key}")
                elif str_key in ("name", "service_tier"):
                    s = val.strip()
                    if s:
                        new_fb[str_key] = s
                    else:
                        new_fb.pop(str_key, None)
                else:
                    if val.strip():
                        new_fb[str_key] = val
                    else:
                        new_fb.pop(str_key, None)

        if "mode" in fb:
            val = fb["mode"]
            if val is None or (isinstance(val, str) and not val.strip()):
                new_fb.pop("mode", None)
            else:
                new_fb["mode"] = _validate_mode(val)

        out.append(new_fb)
    return out


def _format_bot_response(bot_id: str, merged: dict[str, Any], *, has_binding: bool) -> dict[str, Any]:
    t_sec = int(merged.get("timeout_sec", 1200))
    idle_sec = int(merged.get("idle_timeout_sec", 180))
    hb_sec = int(merged.get("heartbeat_sec", 180))
    role_tier = str(merged.get("service_tier", ""))
    role_mode = str(merged.get("mode", "workspace_write" if bot_id in {"dev", "release"} else "read_only"))
    req_access = required_access_for_role(bot_id, fallback_mode=role_mode)
    eff_access = effective_access(bot_id, role_mode)
    conflict = is_access_conflict(bot_id, role_mode)
    fb_list: list[dict[str, Any]] = []
    for fb in (merged.get("fallback") or []):
        if not isinstance(fb, dict):
            continue
        fb_list.append({
            "cli": fb["cli"],
            "model": fb["model"],
            "effort": fb["effort"],
            "timeout_sec": int(fb.get("timeout_sec", t_sec)),
            "idle_timeout_sec": int(fb.get("idle_timeout_sec", idle_sec)),
            "heartbeat_sec": int(fb.get("heartbeat_sec", hb_sec)),
            "service_tier": str(fb.get("service_tier", role_tier)),
            "name": str(fb.get("name", bot_id)),
            "description": str(fb.get("description", "")),
            "system_prompt": str(fb.get("system_prompt", "")),
            "mode": str(fb.get("mode", "read_only")),
        })
    return {
        "id": bot_id,
        "role": bot_id,
        "name": str(merged.get("name") or bot_id),
        "description": str(merged.get("description", "")),
        "system_prompt": str(merged.get("system_prompt", "")),
        "mode": role_mode,
        "required_access": req_access,
        "effective_access": eff_access,
        "access_conflict": conflict,
        "cli": merged["cli"],
        "model": merged["model"],
        "effort": merged["effort"],
        "timeout_sec": t_sec,
        "idle_timeout_sec": idle_sec,
        "heartbeat_sec": hb_sec,
        "service_tier": role_tier,
        "fallback": fb_list,
        "has_feishu_binding": bool(has_binding),
    }


def save_bot_config(cfg_path: Path, bot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _BOT_ID.fullmatch(bot_id):
        raise ValueError("invalid bot_id")
    if not isinstance(payload, dict):
        raise ValueError("invalid bot payload")

    def _mutate(raw: dict[str, Any]) -> dict[str, Any]:
        roles = raw.setdefault("roles", {})
        if not isinstance(roles, dict):
            raise ValueError("roles must be a mapping")
        existing_raw = roles.get(bot_id)
        is_new = existing_raw is None
        if existing_raw is not None and not isinstance(existing_raw, dict):
            raise ValueError("invalid existing role config")
        merged: dict[str, Any] = copy.deepcopy(existing_raw) if isinstance(existing_raw, dict) else {}

        for req_key, validator in (
            ("cli", _validate_cli),
            ("model", _validate_model),
            ("effort", _validate_effort),
        ):
            if req_key in payload:
                merged[req_key] = validator(payload[req_key])
            elif req_key not in merged:
                raise ValueError(f"missing required field: {req_key}")
            else:
                merged[req_key] = validator(merged[req_key])

        if "mode" in payload:
            merged["mode"] = _validate_mode(payload["mode"])
        elif is_new:
            merged["mode"] = "workspace_write" if bot_id in {"dev", "release"} else "read_only"

        for num_key in _ROLE_NUM_KEYS:
            if num_key in payload:
                if payload[num_key] is None:
                    merged.pop(num_key, None)
                else:
                    merged[num_key] = _validate_pos_int(payload[num_key], num_key)

        for str_key in _ROLE_OPT_STR_KEYS:
            if str_key in payload:
                val = payload[str_key]
                if val is None:
                    merged.pop(str_key, None)
                elif not isinstance(val, str):
                    raise ValueError(f"invalid {str_key}")
                elif str_key in ("name", "service_tier"):
                    s = val.strip()
                    if s:
                        merged[str_key] = s
                    else:
                        merged.pop(str_key, None)
                else:
                    if val.strip():
                        merged[str_key] = val
                    else:
                        merged.pop(str_key, None)

        if "fallback" in payload:
            merged_fb = _merge_fallback_list(
                payload["fallback"],
                existing_raw.get("fallback") if isinstance(existing_raw, dict) else None,
            )
            if merged_fb is None:
                merged.pop("fallback", None)
            else:
                merged["fallback"] = merged_fb

        roles[bot_id] = merged

        env_file = payload.get("feishu_env_file")
        if env_file:
            raw.setdefault("feishu", {}).setdefault("bots", {})[bot_id] = {
                "name": str(merged.get("name") or bot_id),
                "env_file": str(env_file),
            }

        has_binding = bot_id in (raw.get("feishu", {}).get("bots", {}) or {})
        return _format_bot_response(bot_id, merged, has_binding=has_binding)

    return update_config_yaml(cfg_path, _mutate)

def save_role_config(cfg_path: Path, role: str, payload: dict[str, Any]) -> dict[str, Any]:
    return save_bot_config(cfg_path, role, payload)


def delete_bot_config(cfg_path: Path, bot_id: str) -> bool:
    if bot_id == "supervisor":
        raise ValueError("cannot delete supervisor")

    def _mutate(raw: dict[str, Any]) -> bool:
        roles = raw.setdefault("roles", {})
        if not isinstance(roles, dict) or bot_id not in roles:
            raise SkipWrite(False)
        from .workflows import load_workflows
        for wf in load_workflows(raw.get("workflows")).values():
            for step in wf.steps:
                if step.bot_id == bot_id:
                    raise ValueError("bot is referenced by workflow")
        del roles[bot_id]
        if bot_id in (raw.get("feishu", {}).get("bots", {}) or {}):
            del raw["feishu"]["bots"][bot_id]
        return True

    return update_config_yaml(cfg_path, _mutate)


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
    if hasattr(orch, "drain_dev_queue"):
        orch.drain_dev_queue()
    return new_cfg


def probe_github_repo(cfg: AppConfig, repo_input: str) -> dict[str, Any]:
    value = repo_input.strip().removeprefix("https://github.com/").removeprefix("http://github.com/").rstrip("/")
    value = value[:-4] if value.endswith(".git") else value
    if not _REPO.fullmatch(value):
        raise ValueError("repository must be owner/repo")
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
    tests: list[list[str]] = []
    setup_commands: list[list[str]] = []
    stacks: list[str] = []
    if "go.mod" in files:
        stacks.append("Go")
        tests.append(["go", "test", "-mod=readonly", "./..."])
    if "Package.swift" in files:
        stacks.append("Swift")
        tests.append(["swift", "test"])
    if "Makefile" in files and "test:" in (project / "Makefile").read_text(errors="ignore"):
        tests.append(["make", "test"])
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
        except Exception:
            pass
    return {
        "id": suggested,
        "label": data.get("name", suggested),
        "aliases": [suggested],
        "repository": value,
        "default_branch": ((data.get("defaultBranchRef") or {}).get("name") or "main"),
        "stack": " / ".join(stacks),
        "description": data.get("description") or "",
        "test_commands": tests,
        "setup_commands": setup_commands,
        "shared_links": [],
        "sensitive_paths": [],
        "max_dev_concurrency": 0,
        "deploy": {"type": "none"},
    }
