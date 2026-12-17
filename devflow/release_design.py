"""Natural-language release recipe drafting, workflow inspection, deterministic validation, and diffing."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, replace
import difflib
import hashlib
import json
from pathlib import Path
import re
import shlex
from typing import Any
import yaml

from .config import AppConfig, RoleConfig
from .release import validate_release_config_dict

_MAX_WORKFLOW_BYTES = 256 * 1024

_RELEASE_ACTION_PREFIXES: tuple[str, ...] = (
    "softprops/action-gh-release",
    "actions/create-release",
    "ncipollo/release-action",
    "goreleaser/goreleaser-action",
    "taiki-e/create-gh-release-action",
    "marvinpinto/action-automatic-releases",
    "elgohr/github-release-action",
    "svenstaro/upload-release-action",
)

_RELEASE_RUN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gh release create", re.compile(r"\bgh\s+release\s+create\b", re.IGNORECASE)),
    ("git tag", re.compile(r"\bgit\s+tag\b", re.IGNORECASE)),
    ("git push --tags", re.compile(r"\bgit\s+push\b[^\n]*--tags\b", re.IGNORECASE)),
    ("git push refs/tags", re.compile(r"\bgit\s+push\b[^\n]*refs/tags/", re.IGNORECASE)),
    ("goreleaser release", re.compile(r"\bgoreleaser\s+release\b", re.IGNORECASE)),
)

_PACKAGING_TOP_RE = re.compile(
    r"^(?:readme(?:\.[^.]+)?|makefile|justfile|dockerfile(?:\.[^.]+)?|docker-compose(?:\.[^.]+)?|"
    r"\.goreleaser(?:\.[^.]+)?|pyproject\.toml|package\.json|cargo\.toml|go\.mod|package\.swift|"
    r"taskfile(?:\.[^.]+)?|release[^/]*|deploy[^/]*)$",
    re.IGNORECASE,
)

_DANGEROUS_COMMAND_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "rm_rf",
        "包含高危递归强制删除命令（rm -rf）",
        re.compile(
            r"(?:^|[\s;&|`(])rm\s+(?:[^\n;&|]*\s)?"
            r"(?:-(?:[a-zA-Z]*r[a-zA-Z]*f|[a-zA-Z]*f[a-zA-Z]*r)\b"
            r"|-(?:[a-zA-Z]*r)\b(?:\s+[^\n;&|]*?)?\s+-(?:[a-zA-Z]*f)\b"
            r"|-(?:[a-zA-Z]*f)\b(?:\s+[^\n;&|]*?)?\s+-(?:[a-zA-Z]*r)\b"
            r"|--recursive\b[^\n;&|]*--force\b"
            r"|--force\b[^\n;&|]*--recursive\b)"
        ),
    ),
    (
        "curl_pipe_sh",
        "包含从网络下载并直接管道执行脚本的高危模式（curl/wget ... | sh）",
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:env\s+)?(?:ba|da|z|a|k)?sh\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sudo",
        "包含提权命令（sudo）",
        re.compile(r"(?:^|[\s;&|`(])sudo(?:\s|$)"),
    ),
    (
        "ssh_dir_write",
        "包含读写 ~/.ssh 或 authorized_keys 的高危路径操作",
        re.compile(
            r"(?:~|\$HOME|\$\{HOME\}|/root|/home/[^/\s]+)?/\.ssh(?:/|\b)|\bauthorized_keys\b",
            re.IGNORECASE,
        ),
    ),
)

_SHELL_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n", "(", ")", "`"})
_SHELL_BINS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_HOST_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_IPV6_HOST_RE = re.compile(r"^[0-9A-Fa-f:.]+$")
_BRACKETED_IPV6_SPEC_RE = re.compile(r"^(?:[^\s:/@]+@)?\[([0-9A-Fa-f:.]+)\]:.*$")
_FALLBACK_TOKEN_RE = re.compile(r";|&&|\|\||[&|()\n`]|[^\s;&|()\n`]+")

# OpenSSH ssh/scp short options that take a separate argument when not attached to the flag token.
_SSH_VALUE_OPTS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_SCP_VALUE_OPTS = frozenset("cDFiJloPSX")
# rsync short/long options that take a separate argument when not using =value.
_RSYNC_SHORT_VALUE_OPTS = frozenset("eBMTf@")
_RSYNC_LONG_VALUE_OPTS = frozenset({
    "--rsh",
    "--rsync-path",
    "--exclude",
    "--exclude-from",
    "--include",
    "--include-from",
    "--files-from",
    "--filter",
    "--chmod",
    "--chown",
    "--usermap",
    "--groupmap",
    "--bwlimit",
    "--timeout",
    "--contimeout",
    "--port",
    "--password-file",
    "--link-dest",
    "--compare-dest",
    "--copy-dest",
    "--backup-dir",
    "--suffix",
    "--log-file",
    "--log-file-format",
    "--out-format",
    "--info",
    "--debug",
    "--max-size",
    "--min-size",
    "--modify-window",
    "--iconv",
    "--address",
    "--sockopts",
    "--partial-dir",
    "--temp-dir",
    "--block-size",
    "--compress-level",
    "--skip-compress",
    "--stop-after",
    "--stop-at",
    "--early-input",
    "--write-batch",
    "--only-write-batch",
    "--read-batch",
    "--protocol",
    "--remote-option",
    "--max-delete",
    "--checksum-choice",
    "--compress-choice",
    "--stderr",
})

_WORKFLOW_INPUT_TYPE_MAP: dict[str, frozenset[str]] = {
    "string": frozenset({"string"}),
    "boolean": frozenset({"bool"}),
    "choice": frozenset({"enum"}),
    "number": frozenset({"int", "float"}),
    "environment": frozenset({"string", "enum"}),
}


@dataclass(frozen=True)
class MergedReleaseDraft:
    merged: dict[str, Any] | None
    touched_recipes: set[str] = field(default_factory=set)
    deleted_recipes: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReleaseDraftValidation:
    draft: dict[str, Any]
    findings: list[dict[str, Any]] = field(default_factory=list)
    extra_questions: list[str] = field(default_factory=list)

    @property
    def has_blockers(self) -> bool:
        return any(f.get("severity") == "blocker" for f in self.findings)


def resolve_release_designer_role(cfg: AppConfig) -> RoleConfig:
    """Resolve the read-only role config for release drafting (release_designer -> triage -> supervisor)."""
    roles = getattr(cfg, "roles", {}) or {}
    if "release_designer" in roles:
        base = roles["release_designer"]
        return replace(base, mode="read_only")
    if "triage" in roles:
        base = roles["triage"]
        return replace(
            base,
            role="release_designer",
            timeout_sec=max(int(base.timeout_sec), 300),
            idle_timeout_sec=max(int(base.idle_timeout_sec), 120),
            mode="read_only",
        )
    if "supervisor" in roles:
        base = roles["supervisor"]
        return replace(
            base,
            role="release_designer",
            timeout_sec=max(int(base.timeout_sec), 300),
            idle_timeout_sec=max(int(base.idle_timeout_sec), 120),
            mode="read_only",
        )
    if roles:
        base = next(iter(roles.values()))
        return replace(
            base,
            role="release_designer",
            timeout_sec=max(int(base.timeout_sec), 300),
            idle_timeout_sec=max(int(base.idle_timeout_sec), 120),
            mode="read_only",
        )
    raise ValueError("No roles configured in AppConfig for release_designer")


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def parse_workflow_dispatch_yaml(yaml_text: str, filename: str = "") -> dict[str, Any]:
    """Parse a GitHub Actions workflow YAML for `workflow_dispatch.inputs` and release/tag signals.

    Compatible with PyYAML's YAML 1.1 quirk where an unquoted top-level `on:` key is loaded as `True`.
    """
    result: dict[str, Any] = {
        "file": filename,
        "name": "",
        "has_workflow_dispatch": False,
        "inputs": {},
        "creates_release_or_tag": False,
        "release_signals": [],
        "parse_error": "",
    }
    try:
        raw = yaml.safe_load(yaml_text)
    except Exception as exc:
        result["parse_error"] = str(exc)
        return result

    if not isinstance(raw, dict):
        result["parse_error"] = "workflow YAML root is not a mapping"
        return result

    result["name"] = str(raw.get("name") or "").strip()

    # PyYAML parses unquoted `on:` as boolean True (YAML 1.1).
    on_section: Any = None
    if "on" in raw:
        on_section = raw["on"]
    elif True in raw:
        on_section = raw[True]

    has_wd = False
    wd_body: Any = None
    if isinstance(on_section, str):
        has_wd = on_section.strip() == "workflow_dispatch"
    elif isinstance(on_section, list):
        has_wd = any(isinstance(x, str) and x.strip() == "workflow_dispatch" for x in on_section)
    elif isinstance(on_section, dict):
        if "workflow_dispatch" in on_section:
            has_wd = True
            wd_body = on_section.get("workflow_dispatch")

    result["has_workflow_dispatch"] = has_wd

    parsed_inputs: dict[str, dict[str, Any]] = {}
    if has_wd and isinstance(wd_body, dict):
        raw_inputs = wd_body.get("inputs")
        if isinstance(raw_inputs, dict):
            for iname_raw, spec in raw_inputs.items():
                iname = str(iname_raw).strip()
                if not iname:
                    continue
                spec_dict = spec if isinstance(spec, dict) else {}
                raw_type = str(spec_dict.get("type") or "string").strip().lower() or "string"
                required = bool(spec_dict.get("required", False))
                default_val = spec_dict.get("default")
                desc = str(spec_dict.get("description") or "").strip()
                raw_opts = spec_dict.get("options")
                options = [str(o) for o in raw_opts] if isinstance(raw_opts, list) else []
                parsed_inputs[iname] = {
                    "type": raw_type,
                    "required": required,
                    "default": default_val,
                    "description": desc,
                    "options": options,
                }
    result["inputs"] = parsed_inputs

    # Detect GitHub Release / git tag creation steps
    signals: list[str] = []
    seen_signals: set[str] = set()

    def _add_signal(sig: str) -> None:
        if sig not in seen_signals:
            seen_signals.add(sig)
            signals.append(sig)

    jobs = raw.get("jobs")
    if isinstance(jobs, dict):
        for job_cfg in jobs.values():
            if not isinstance(job_cfg, dict):
                continue
            steps = job_cfg.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict):
                    continue
                uses = str(step.get("uses") or "").strip()
                uses_low = uses.lower()
                for prefix in _RELEASE_ACTION_PREFIXES:
                    if uses_low.startswith(prefix):
                        _add_signal(f"uses:{uses}")
                run_cmd = str(step.get("run") or "")
                if run_cmd:
                    for label, pat in _RELEASE_RUN_PATTERNS:
                        if pat.search(run_cmd):
                            _add_signal(f"run:{label}")

    result["creates_release_or_tag"] = bool(signals)
    result["release_signals"] = signals
    return result


def inspect_repo_release_context(mirror_dir: Path) -> dict[str, Any]:
    """Read `.github/workflows/*.{yml,yaml}`, top-level directory listing, and packaging scripts safely."""
    ctx: dict[str, Any] = {
        "mirror_exists": False,
        "top_level_entries": [],
        "packaging_files": [],
        "workflows": {},
    }
    if not mirror_dir or not mirror_dir.is_dir():
        return ctx

    try:
        root = mirror_dir.resolve()
    except OSError:
        return ctx

    ctx["mirror_exists"] = True

    top_entries: list[str] = []
    packaging_files: list[str] = []
    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.name == ".git":
                continue
            label = f"{entry.name}/" if entry.is_dir() else entry.name
            top_entries.append(label)
            if entry.is_file() and _PACKAGING_TOP_RE.match(entry.name):
                packaging_files.append(entry.name)
    except OSError:
        pass

    for sub_name in ("scripts", "deploy", "packaging"):
        sub_dir = root / sub_name
        if not sub_dir.is_dir():
            continue
        try:
            resolved_sub = sub_dir.resolve()
        except OSError:
            continue
        if not _is_within(resolved_sub, root):
            continue
        try:
            for child in sorted(resolved_sub.iterdir(), key=lambda p: p.name):
                try:
                    resolved_child = child.resolve()
                except OSError:
                    continue
                if not _is_within(resolved_child, root) or not resolved_child.is_file():
                    continue
                packaging_files.append(f"{sub_name}/{child.name}")
                if len(packaging_files) >= 60:
                    break
        except OSError:
            continue

    ctx["top_level_entries"] = top_entries[:80]
    ctx["packaging_files"] = packaging_files[:60]

    wf_dir = root / ".github" / "workflows"
    workflows: dict[str, dict[str, Any]] = {}
    if wf_dir.is_dir():
        try:
            resolved_wf_dir = wf_dir.resolve()
        except OSError:
            resolved_wf_dir = None
        if resolved_wf_dir is not None and _is_within(resolved_wf_dir, root):
            try:
                candidates = sorted(
                    (
                        p
                        for p in resolved_wf_dir.iterdir()
                        if p.suffix.lower() in {".yml", ".yaml"}
                    ),
                    key=lambda p: p.name,
                )
            except OSError:
                candidates = []
            for wf_path in candidates:
                try:
                    resolved_wf = wf_path.resolve()
                    if not _is_within(resolved_wf, root) or not resolved_wf.is_file():
                        continue
                    if resolved_wf.stat().st_size > _MAX_WORKFLOW_BYTES:
                        workflows[wf_path.name] = {
                            "file": wf_path.name,
                            "name": "",
                            "has_workflow_dispatch": False,
                            "inputs": {},
                            "creates_release_or_tag": False,
                            "release_signals": [],
                            "parse_error": "workflow file too large",
                        }
                        continue
                    text = resolved_wf.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    workflows[wf_path.name] = {
                        "file": wf_path.name,
                        "name": "",
                        "has_workflow_dispatch": False,
                        "inputs": {},
                        "creates_release_or_tag": False,
                        "release_signals": [],
                        "parse_error": str(exc),
                    }
                    continue
                workflows[wf_path.name] = parse_workflow_dispatch_yaml(text, filename=wf_path.name)

    ctx["workflows"] = workflows
    return ctx


def compute_release_base_hash(release_dict: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 digest of a project's release config for stale-overwrite detection."""
    normalized = json.dumps(
        release_dict if isinstance(release_dict, dict) else {},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def merge_release_draft(
    existing_release: dict[str, Any] | None,
    model_patch: Any,
) -> MergedReleaseDraft:
    """Merge a model release patch onto the project's existing release config.

    - Preserves all unmentioned existing recipes untouched.
    - Supports both strict schema format (`recipes: [{name, recipe_json}]`) and dict format (`recipes: {name: dict}`).
    - Records parse errors and returns `merged=None` if `recipe_json` is invalid JSON or non-dict.
    """
    if not isinstance(model_patch, dict):
        return MergedReleaseDraft(merged=None, errors=["model release patch must be an object"])

    if isinstance(existing_release, dict) and isinstance(existing_release.get("recipes"), dict):
        merged: dict[str, Any] = copy.deepcopy(existing_release)
        merged["recipes"] = copy.deepcopy(existing_release["recipes"])
    else:
        merged = {"default": "", "recipes": {}}

    errors: list[str] = []
    touched: set[str] = set()
    deleted: set[str] = set()

    raw_deletes = model_patch.get("delete_recipes")
    if raw_deletes is not None:
        if not isinstance(raw_deletes, list):
            errors.append("release.delete_recipes 必须是字符串数组")
        else:
            for item in raw_deletes:
                dname = str(item or "").strip()
                if dname and dname in merged["recipes"]:
                    del merged["recipes"][dname]
                    deleted.add(dname)

    raw_recipes = model_patch.get("recipes")
    if raw_recipes is not None:
        if isinstance(raw_recipes, list):
            for idx, item in enumerate(raw_recipes):
                if not isinstance(item, dict):
                    errors.append(f"release.recipes[{idx}] 必须是对象")
                    continue
                rname = str(item.get("name") or "").strip()
                if not rname:
                    errors.append(f"release.recipes[{idx}] 缺少方案名 name")
                    continue
                raw_rj = item.get("recipe_json")
                if isinstance(raw_rj, str):
                    try:
                        parsed_rcfg = json.loads(raw_rj)
                    except (TypeError, ValueError, json.JSONDecodeError) as exc:
                        errors.append(f"方案 `{rname}` 的 recipe_json 不是合法 JSON: {exc}")
                        continue
                    if not isinstance(parsed_rcfg, dict):
                        errors.append(f"方案 `{rname}` 的 recipe_json 必须解析为 JSON 对象")
                        continue
                    merged["recipes"][rname] = parsed_rcfg
                    touched.add(rname)
                    deleted.discard(rname)
                elif isinstance(raw_rj, dict):
                    merged["recipes"][rname] = copy.deepcopy(raw_rj)
                    touched.add(rname)
                    deleted.discard(rname)
                else:
                    errors.append(f"方案 `{rname}` 缺少合法的 recipe_json 字符串")
        elif isinstance(raw_recipes, dict):
            for rname_raw, rcfg in raw_recipes.items():
                rname = str(rname_raw or "").strip()
                if not rname:
                    errors.append("release.recipes 包含空方案名")
                    continue
                if isinstance(rcfg, str):
                    try:
                        parsed_rcfg = json.loads(rcfg)
                    except (TypeError, ValueError, json.JSONDecodeError) as exc:
                        errors.append(f"方案 `{rname}` 的 recipe_json 不是合法 JSON: {exc}")
                        continue
                    if not isinstance(parsed_rcfg, dict):
                        errors.append(f"方案 `{rname}` 必须为 JSON 对象")
                        continue
                    merged["recipes"][rname] = parsed_rcfg
                elif isinstance(rcfg, dict):
                    merged["recipes"][rname] = copy.deepcopy(rcfg)
                else:
                    errors.append(f"方案 `{rname}` 必须是对象")
                    continue
                touched.add(rname)
                deleted.discard(rname)
        else:
            errors.append("release.recipes 必须是数组或对象")

    if errors:
        return MergedReleaseDraft(merged=None, touched_recipes=touched, deleted_recipes=deleted, errors=errors)

    raw_default = model_patch.get("default")
    if isinstance(raw_default, str) and raw_default.strip():
        merged["default"] = raw_default.strip()

    if "allow_after_merge_irreversible" in model_patch and model_patch["allow_after_merge_irreversible"] is not None:
        merged["allow_after_merge_irreversible"] = bool(model_patch["allow_after_merge_irreversible"])

    return MergedReleaseDraft(merged=merged, touched_recipes=touched, deleted_recipes=deleted, errors=[])


def _normalize_workflow_name(wf_ref: str) -> str:
    cleaned = str(wf_ref or "").strip().replace("\\", "/")
    if cleaned.startswith(".github/workflows/"):
        cleaned = cleaned[len(".github/workflows/"):]
    return cleaned


def _normalize_host_token(raw: str) -> str:
    """Extract a bare hostname/IP from [user@]host[:port], [user@][ipv6][:port], or ssh/scp/rsync URI."""
    s = str(raw or "").strip()
    if not s:
        return ""
    lower = s.lower()
    for scheme in ("ssh://", "scp://", "rsync://"):
        if lower.startswith(scheme):
            s = s[len(scheme):].split("/", 1)[0]
            break
    if "@" in s:
        s = s.rsplit("@", 1)[1].strip()
    if not s:
        return ""
    if s.startswith("["):
        end = s.find("]")
        if end == -1:
            return ""
        ipv6 = s[1:end].strip()
        return ipv6 if _IPV6_HOST_RE.fullmatch(ipv6) else ""
    if ":" in s:
        host_part, port_part = s.rsplit(":", 1)
        if port_part.isdigit():
            s = host_part.strip()
        else:
            return ""
    if _HOST_TOKEN_RE.fullmatch(s):
        return s
    return ""


def _parse_remote_spec_host(
    token: str,
    *,
    allow_double_colon: bool = False,
    uri_schemes: tuple[str, ...] = (),
) -> str | None:
    """Extract remote hostname from an scp/rsync positional argument, returning None for local paths."""
    s = str(token or "").strip()
    if not s:
        return None
    lower = s.lower()
    for scheme in uri_schemes:
        if lower.startswith(scheme):
            host = _normalize_host_token(s)
            return host or None
    if "://" in s:
        return None
    if s.startswith(("/", "./", "../", "~/")):
        return None
    m_v6 = _BRACKETED_IPV6_SPEC_RE.match(s)
    if m_v6:
        return m_v6.group(1)
    if allow_double_colon and "::" in s:
        host_part = s.split("::", 1)[0]
        if not host_part or "/" in host_part:
            return None
        host = _normalize_host_token(host_part)
        return host or None
    colon_idx = s.find(":")
    if colon_idx <= 0:
        return None
    if colon_idx == 1 and len(s) > 2 and s[2] == "\\":
        return None
    host_part = s[:colon_idx]
    if "/" in host_part:
        return None
    host = _normalize_host_token(host_part)
    return host or None


def _tokenize_shell_text(text: str) -> list[str]:
    """Tokenize a shell command string while preserving command separators."""
    s = str(text or "")
    if not s.strip():
        return []
    try:
        lex = shlex.shlex(s, posix=True, punctuation_chars=";&|()\n`")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return _FALLBACK_TOKEN_RE.findall(s)


def _split_token_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in _SHELL_SEPARATORS:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _extract_hosts_from_jump_spec(spec: str) -> list[str]:
    hosts: list[str] = []
    for part in str(spec or "").split(","):
        cleaned = part.strip()
        if not cleaned or cleaned.lower() == "none":
            continue
        host = _normalize_host_token(cleaned)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _extract_hosts_from_ssh_opt(opt_val: str, *, _depth: int = 0) -> list[str]:
    s = str(opt_val or "").strip()
    if not s or _depth >= 5:
        return []
    m = re.match(r"^(ProxyJump|ProxyCommand)\s*(?:=|\s)\s*(.+)$", s, re.IGNORECASE)
    if not m:
        return []
    key = m.group(1).lower()
    val = m.group(2).strip()
    if key == "proxyjump":
        return _extract_hosts_from_jump_spec(val)
    return _extract_ssh_hosts_from_text(val, _depth=_depth + 1)


def _scan_short_flag_cluster(
    flag_token: str,
    next_token: str | None,
    value_opts: frozenset[str],
) -> tuple[bool, list[tuple[str, str]]]:
    """Scan a short-flag cluster like `-Tq`, `-p2222`, or `-Tp 2222`.

    Returns `(consumed_next, [(opt_char, opt_value), ...])`.
    """
    flags = flag_token[1:]
    extracted: list[tuple[str, str]] = []
    for idx, ch in enumerate(flags):
        if ch in value_opts:
            attached = flags[idx + 1:]
            if attached:
                extracted.append((ch, attached))
                return False, extracted
            if next_token is not None:
                extracted.append((ch, next_token))
                return True, extracted
            return False, extracted
    return False, extracted


def _strip_command_wrappers(seg: list[str]) -> list[str]:
    """Skip leading env assignments and simple wrappers (`env`, `nohup`, `command`, `exec`, `time`, `sudo`, `timeout`)."""
    i = 0
    n = len(seg)
    while i < n:
        tok = seg[i]
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        cmd = Path(tok).name
        if cmd == "env":
            i += 1
            while i < n:
                t = seg[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-C", "-S"}:
                    i += 2
                    continue
                if t.startswith("-") or _ENV_ASSIGN_RE.match(t):
                    i += 1
                    continue
                break
            continue
        if cmd in {"command", "exec", "nohup", "time"}:
            i += 1
            while i < n and seg[i].startswith("-"):
                if seg[i] == "--":
                    i += 1
                    break
                i += 1
            continue
        if cmd == "sudo":
            i += 1
            while i < n and seg[i].startswith("-"):
                t = seg[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-g", "-h", "-p", "-C", "-T", "-r", "-t"}:
                    i += 2
                    continue
                i += 1
            continue
        if cmd == "timeout":
            i += 1
            while i < n and seg[i].startswith("-"):
                t = seg[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-k", "-s", "--kill-after", "--signal"}:
                    i += 2
                    continue
                i += 1
            # Skip duration positional argument
            if i < n:
                i += 1
            continue
        break
    return seg[i:]


def _extract_hosts_from_segment(seg: list[str], *, _depth: int = 0) -> list[str]:
    if not seg or _depth >= 5:
        return []
    seg = _strip_command_wrappers(seg)
    if not seg:
        return []

    found: list[str] = []

    def _add(host: str | None) -> None:
        if host and host not in found:
            found.append(host)

    cmd = Path(seg[0]).name

    # Shell wrapper (`sh -c ...`, `bash -lc ...`, `bash -euo pipefail -c ...`)
    if cmd in _SHELL_BINS:
        i = 1
        saw_c = False
        while i < len(seg):
            tok = seg[i]
            if tok == "--":
                i += 1
                break
            if tok.startswith("-") and tok != "-" and not tok.startswith("--"):
                if "c" in tok[1:]:
                    saw_c = True
                i += 2 if tok.endswith("o") else 1
                continue
            if tok.startswith("+"):
                i += 2 if tok.endswith("o") else 1
                continue
            break
        if saw_c and i < len(seg):
            script_tok = seg[i]
            for h in _extract_ssh_hosts_from_text(script_tok, _depth=_depth + 1):
                _add(h)
            # Also handle pre-joined argv strings (`sh -c scp a user@host:/tmp`) where script tokens were flattened
            if i + 1 < len(seg) and not any(ch.isspace() for ch in script_tok):
                for h in _extract_ssh_hosts_from_tokens(seg[i:], _depth=_depth + 1):
                    _add(h)
        return found

    # ssh [options] destination [command ...]
    if cmd == "ssh":
        i = 1
        after_double_dash = False
        while i < len(seg):
            tok = seg[i]
            if not after_double_dash:
                if tok == "--":
                    after_double_dash = True
                    i += 1
                    continue
                if tok.startswith("-") and tok != "-" and not tok.startswith("--"):
                    next_tok = seg[i + 1] if i + 1 < len(seg) else None
                    consumed, opt_vals = _scan_short_flag_cluster(tok, next_tok, _SSH_VALUE_OPTS)
                    for opt_ch, opt_val in opt_vals:
                        if opt_ch == "J":
                            for h in _extract_hosts_from_jump_spec(opt_val):
                                _add(h)
                        elif opt_ch == "o":
                            for h in _extract_hosts_from_ssh_opt(opt_val, _depth=_depth):
                                _add(h)
                    i += 2 if consumed else 1
                    continue
            # First positional argument is the SSH destination
            _add(_normalize_host_token(tok))
            rest = seg[i + 1:]
            if rest:
                if len(rest) == 1 and (any(ch.isspace() for ch in rest[0]) or any(sep in rest[0] for sep in (";", "&&", "||", "|", "\n"))):
                    for h in _extract_ssh_hosts_from_text(rest[0], _depth=_depth + 1):
                        _add(h)
                else:
                    for h in _extract_hosts_from_segment(rest, _depth=_depth + 1):
                        _add(h)
            break
        return found

    # scp [options] source ... target
    if cmd == "scp":
        i = 1
        after_double_dash = False
        while i < len(seg):
            tok = seg[i]
            if not after_double_dash:
                if tok == "--":
                    after_double_dash = True
                    i += 1
                    continue
                if tok.startswith("-") and tok != "-" and not tok.startswith("--"):
                    next_tok = seg[i + 1] if i + 1 < len(seg) else None
                    consumed, opt_vals = _scan_short_flag_cluster(tok, next_tok, _SCP_VALUE_OPTS)
                    for opt_ch, opt_val in opt_vals:
                        if opt_ch == "J":
                            for h in _extract_hosts_from_jump_spec(opt_val):
                                _add(h)
                        elif opt_ch == "o":
                            for h in _extract_hosts_from_ssh_opt(opt_val, _depth=_depth):
                                _add(h)
                    i += 2 if consumed else 1
                    continue
            _add(_parse_remote_spec_host(tok, allow_double_colon=False, uri_schemes=("scp://",)))
            i += 1
        return found

    # rsync [options] src ... dest
    if cmd == "rsync":
        i = 1
        after_double_dash = False
        while i < len(seg):
            tok = seg[i]
            if not after_double_dash:
                if tok == "--":
                    after_double_dash = True
                    i += 1
                    continue
                if tok.startswith("--"):
                    if tok.startswith("--rsh="):
                        for h in _extract_ssh_hosts_from_text(tok.split("=", 1)[1], _depth=_depth + 1):
                            _add(h)
                        i += 1
                        continue
                    if "=" in tok:
                        i += 1
                        continue
                    if tok in _RSYNC_LONG_VALUE_OPTS:
                        if tok == "--rsh" and i + 1 < len(seg):
                            for h in _extract_ssh_hosts_from_text(seg[i + 1], _depth=_depth + 1):
                                _add(h)
                        i += 2
                        continue
                    i += 1
                    continue
                if tok.startswith("-") and tok != "-":
                    next_tok = seg[i + 1] if i + 1 < len(seg) else None
                    consumed, opt_vals = _scan_short_flag_cluster(tok, next_tok, _RSYNC_SHORT_VALUE_OPTS)
                    for opt_ch, opt_val in opt_vals:
                        if opt_ch == "e":
                            for h in _extract_ssh_hosts_from_text(opt_val, _depth=_depth + 1):
                                _add(h)
                    i += 2 if consumed else 1
                    continue
            _add(_parse_remote_spec_host(tok, allow_double_colon=True, uri_schemes=("rsync://",)))
            i += 1
        return found

    return found


def _extract_ssh_hosts_from_tokens(tokens: list[str], *, _depth: int = 0) -> list[str]:
    if not tokens or _depth >= 5:
        return []
    found: list[str] = []
    for seg in _split_token_segments(tokens):
        for host in _extract_hosts_from_segment(seg, _depth=_depth):
            if host not in found:
                found.append(host)
    return found


def _extract_ssh_hosts_from_text(text: str, *, _depth: int = 0) -> list[str]:
    """Token-based remote host extraction for ssh / scp / rsync commands."""
    if not text or _depth >= 5:
        return []
    tokens = _tokenize_shell_text(text)
    return _extract_ssh_hosts_from_tokens(tokens, _depth=_depth)


def _extract_ssh_hosts_from_command(cmd: Any) -> list[str]:
    """Extract remote hosts from either an argv list or a shell command string."""
    if isinstance(cmd, list):
        return _extract_ssh_hosts_from_tokens([str(x) for x in cmd])
    if isinstance(cmd, str):
        return _extract_ssh_hosts_from_text(cmd)
    return []


def _collect_known_hosts(
    existing_release: dict[str, Any] | None,
    existing_deploy: dict[str, Any] | None,
) -> set[str]:
    hosts: set[str] = set()

    def _add_host(val: Any) -> None:
        s = str(val or "").strip()
        if not s:
            return
        hosts.add(s)
        norm = _normalize_host_token(s)
        if norm:
            hosts.add(norm)

    if isinstance(existing_deploy, dict):
        _add_host(existing_deploy.get("ssh_host"))
        for cmd in existing_deploy.get("commands") or []:
            for host in _extract_ssh_hosts_from_command(cmd):
                _add_host(host)

    if isinstance(existing_release, dict) and isinstance(existing_release.get("recipes"), dict):
        for rcfg in existing_release["recipes"].values():
            if not isinstance(rcfg, dict):
                continue
            _add_host(rcfg.get("ssh_host"))
            for _label, _cmd_text, raw_cmd in _iter_command_entries(rcfg):
                for host in _extract_ssh_hosts_from_command(raw_cmd):
                    _add_host(host)
    return hosts


def _iter_command_entries(rcfg: dict[str, Any]) -> list[tuple[str, str, Any]]:
    """Extract (field_label, joined_text, raw_cmd) tuples from a command/ssh_artifact/rayctl_ssh recipe."""
    entries: list[tuple[str, str, Any]] = []

    def _add_cmd(label: str, val: Any) -> None:
        if isinstance(val, str) and val.strip():
            entries.append((label, val, val))
        elif isinstance(val, list):
            if val and all(isinstance(x, list) for x in val):
                for idx, sub in enumerate(val):
                    joined = " ".join(str(x) for x in sub)
                    if joined.strip():
                        entries.append((f"{label}[{idx}]", joined, sub))
            else:
                joined = " ".join(str(x) for x in val)
                if joined.strip():
                    entries.append((label, joined, val))

    _add_cmd("commands", rcfg.get("commands"))
    _add_cmd("build_cmd", rcfg.get("build_cmd"))
    _add_cmd("smoke_cmd", rcfg.get("smoke_cmd"))
    _add_cmd("reload_when_idle_cmd", rcfg.get("reload_when_idle_cmd"))
    if isinstance(rcfg.get("remote_bin"), str) and rcfg["remote_bin"].strip():
        entries.append(("remote_bin", rcfg["remote_bin"], rcfg["remote_bin"]))
    for hc_idx, hc in enumerate(rcfg.get("health_checks") or []):
        if isinstance(hc, dict) and hc.get("cmd"):
            _add_cmd(f"health_checks[{hc_idx}].cmd", hc.get("cmd"))
    for env_key in ("env", "build_env"):
        env_map = rcfg.get(env_key)
        if isinstance(env_map, dict):
            for k, v in env_map.items():
                if v is not None and str(v).strip():
                    s_val = str(v)
                    entries.append((f"{env_key}.{k}", s_val, s_val))
    return entries


def _iter_command_texts(rcfg: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract (field_label, text) pairs from a command/ssh_artifact/rayctl_ssh recipe for safety scanning."""
    return [(label, text) for label, text, _raw in _iter_command_entries(rcfg)]


def validate_release_draft(
    draft_release: dict[str, Any],
    *,
    existing_release: dict[str, Any] | None = None,
    existing_deploy: dict[str, Any] | None = None,
    repo_context: dict[str, Any] | None = None,
    touched_recipes: set[str] | None = None,
) -> ReleaseDraftValidation:
    """Deterministically validate a merged release draft and auto-fill missing `irreversible: true`."""
    working: dict[str, Any] = copy.deepcopy(draft_release) if isinstance(draft_release, dict) else {}
    findings: list[dict[str, Any]] = []
    extra_questions: list[str] = []
    seen_questions: set[str] = set()

    def _add_finding(severity: str, code: str, message: str, recipe: str = "") -> None:
        findings.append({
            "severity": severity,
            "code": code,
            "recipe": recipe,
            "message": message,
        })

    def _add_question(q: str) -> None:
        cleaned = q.strip()
        if cleaned and cleaned not in seen_questions:
            seen_questions.add(cleaned)
            extra_questions.append(cleaned)

    recipes = working.get("recipes")
    if not isinstance(recipes, dict) or not recipes:
        _add_finding("blocker", "empty_recipes", "release.recipes 必须是非空对象")
        return ReleaseDraftValidation(draft=working, findings=findings, extra_questions=extra_questions)

    default_name = str(working.get("default") or "").strip()
    if not default_name or default_name not in recipes:
        _add_finding(
            "blocker",
            "invalid_default",
            f"默认方案 default (`{default_name or '(空)'}`) 不存在于 release.recipes 中",
        )
    else:
        # Warn if default transitions from type == "none" to a publishing recipe
        old_default_type = ""
        if isinstance(existing_release, dict) and isinstance(existing_release.get("recipes"), dict):
            old_def = str(existing_release.get("default") or "").strip()
            old_rcfg = existing_release["recipes"].get(old_def)
            if isinstance(old_rcfg, dict):
                old_default_type = str(old_rcfg.get("type") or "none").strip()
        new_def_rcfg = recipes.get(default_name)
        new_default_type = str(new_def_rcfg.get("type") or "none").strip() if isinstance(new_def_rcfg, dict) else "none"
        if old_default_type == "none" and new_default_type != "none":
            _add_finding(
                "warning",
                "default_changed_from_none",
                f"默认发布方案已从无发布动作（none）切换为会执行发布的 `{default_name}`（type=`{new_default_type}`），请确认是否预期",
                recipe=default_name,
            )

    check_names = set(recipes.keys()) if touched_recipes is None else (set(touched_recipes) & set(recipes.keys()))
    workflows = (repo_context or {}).get("workflows") if isinstance(repo_context, dict) else None
    known_hosts = _collect_known_hosts(existing_release, existing_deploy)

    # Per-recipe checks
    for rname, rcfg in recipes.items():
        if not isinstance(rcfg, dict):
            _add_finding("blocker", "invalid_recipe_type", f"方案 `{rname}` 必须是对象", recipe=rname)
            continue
        rtype = str(rcfg.get("type") or "none").strip() or "none"
        is_checked = rname in check_names

        # Driver required fields
        if rtype in {"ssh_artifact", "rayctl_ssh"}:
            if not str(rcfg.get("ssh_host") or "").strip():
                _add_finding("blocker", "missing_required_field", f"方案 `{rname}`（{rtype}）缺少必填字段 `ssh_host`", recipe=rname)
            if not str(rcfg.get("remote_bin") or "").strip():
                _add_finding("blocker", "missing_required_field", f"方案 `{rname}`（{rtype}）缺少必填字段 `remote_bin`", recipe=rname)
        elif rtype == "command":
            cmds = rcfg.get("commands")
            if (
                not isinstance(cmds, list)
                or not cmds
                or not all(isinstance(c, list) and c and all(isinstance(x, str) for x in c) for c in cmds)
            ):
                _add_finding(
                    "blocker",
                    "missing_required_field",
                    f"方案 `{rname}`（command）的 `commands` 必须是非空命令参数列表（如 [[\"make\", \"deploy\"]]）",
                    recipe=rname,
                )

        # Workflow validation (for github_workflow recipes)
        wf_info: dict[str, Any] | None = None
        if rtype == "github_workflow":
            wf_raw = str(rcfg.get("workflow") or "").strip()
            if not wf_raw:
                _add_finding("blocker", "missing_workflow", f"方案 `{rname}` 缺少必填字段 `workflow`", recipe=rname)
            elif ".." in Path(wf_raw).parts or wf_raw.startswith("/"):
                _add_finding("blocker", "invalid_workflow_path", f"方案 `{rname}` 的 workflow 路径非法：`{wf_raw}`", recipe=rname)
            elif workflows is not None:
                wf_name = _normalize_workflow_name(wf_raw)
                wf_info = workflows.get(wf_name)
                if wf_info is None:
                    _add_finding(
                        "blocker",
                        "workflow_not_found",
                        f"方案 `{rname}` 引用的 workflow `{wf_name}` 在默认分支 `.github/workflows/` 中不存在",
                        recipe=rname,
                    )
                    _add_question(
                        f"默认分支不存在 `.github/workflows/{wf_name}`，建议另开任务编写并合入该 workflow 后再配置发布方案 `{rname}`。"
                    )
                elif wf_info.get("parse_error"):
                    _add_finding(
                        "blocker",
                        "workflow_parse_error",
                        f"方案 `{rname}` 引用的 workflow `{wf_name}` YAML 解析失败：{wf_info['parse_error']}",
                        recipe=rname,
                    )
                elif not wf_info.get("has_workflow_dispatch"):
                    _add_finding(
                        "blocker",
                        "workflow_missing_dispatch",
                        f"方案 `{rname}` 引用的 workflow `{wf_name}` 未声明 `workflow_dispatch` 触发器",
                        recipe=rname,
                    )
                    _add_question(
                        f"workflow `{wf_name}` 未声明 `workflow_dispatch`，建议另开任务编写或更新该 workflow 后再配置发布方案 `{rname}`。"
                    )
                else:
                    wf_inputs = wf_info.get("inputs") if isinstance(wf_info.get("inputs"), dict) else {}
                    sha_input = str(rcfg.get("sha_input") or "").strip()
                    if sha_input:
                        if sha_input not in wf_inputs:
                            _add_finding(
                                "blocker",
                                "invalid_sha_input",
                                f"方案 `{rname}` 的 `sha_input` (`{sha_input}`) 在 workflow `{wf_name}` 的 `workflow_dispatch.inputs` 中不存在",
                                recipe=rname,
                            )
                        else:
                            sha_wf_type = str(wf_inputs[sha_input].get("type") or "string").lower()
                            if sha_wf_type not in {"string", "environment"}:
                                _add_finding(
                                    "blocker",
                                    "invalid_sha_input_type",
                                    f"方案 `{rname}` 的 `sha_input` (`{sha_input}`) 在 workflow 中为 `{sha_wf_type}` 类型，无法接收 commit SHA 字符串",
                                    recipe=rname,
                                )

                    static_inputs = rcfg.get("static_inputs")
                    static_keys: set[str] = set()
                    if static_inputs is not None:
                        if not isinstance(static_inputs, dict):
                            _add_finding("blocker", "invalid_static_inputs", f"方案 `{rname}` 的 `static_inputs` 必须是对象", recipe=rname)
                        else:
                            for sk in static_inputs:
                                sk_str = str(sk).strip()
                                static_keys.add(sk_str)
                                if sk_str not in wf_inputs:
                                    _add_finding(
                                        "blocker",
                                        "unknown_static_input",
                                        f"方案 `{rname}` 的 `static_inputs` 包含 workflow `{wf_name}` 未声明的参数 `{sk_str}`",
                                        recipe=rname,
                                    )

                    raw_recipe_inputs = rcfg.get("inputs")
                    recipe_inputs: dict[str, Any] = {}
                    if raw_recipe_inputs is not None:
                        if not isinstance(raw_recipe_inputs, dict):
                            _add_finding("blocker", "invalid_inputs", f"方案 `{rname}` 的 `inputs` 必须是对象", recipe=rname)
                        else:
                            recipe_inputs = raw_recipe_inputs

                    auto_injected = set(static_keys)
                    if sha_input:
                        auto_injected.add(sha_input)

                    # Extra keys not in workflow
                    for k in sorted(recipe_inputs.keys()):
                        if k not in wf_inputs:
                            _add_finding(
                                "blocker",
                                "unknown_workflow_input",
                                f"方案 `{rname}` 声明了 workflow `{wf_name}` 中不存在的参数 `{k}`",
                                recipe=rname,
                            )

                    # Missing workflow inputs (excluding auto-injected sha_input / static_inputs)
                    for k in sorted(wf_inputs.keys()):
                        if k in auto_injected:
                            continue
                        if k not in recipe_inputs:
                            _add_finding(
                                "blocker",
                                "missing_workflow_input",
                                f"方案 `{rname}` 缺少 workflow `{wf_name}` 声明的参数 `{k}`",
                                recipe=rname,
                            )

                    # Per-input required / type / choice enum alignment
                    for k, rspec in recipe_inputs.items():
                        if k not in wf_inputs or not isinstance(rspec, dict):
                            continue
                        wf_spec = wf_inputs[k]
                        wf_req = bool(wf_spec.get("required", False))
                        r_req = bool(rspec.get("required", False))
                        if wf_req != r_req:
                            _add_finding(
                                "blocker",
                                "workflow_input_required_mismatch",
                                f"方案 `{rname}` 参数 `{k}` 的 required={r_req} 与 workflow `{wf_name}` (required={wf_req}) 不一致",
                                recipe=rname,
                            )
                        wf_type = str(wf_spec.get("type") or "string").strip().lower() or "string"
                        r_type = str(rspec.get("type") or "string").strip().lower() or "string"
                        allowed_types = _WORKFLOW_INPUT_TYPE_MAP.get(wf_type, frozenset({"string"}))
                        if r_type not in allowed_types:
                            _add_finding(
                                "blocker",
                                "workflow_input_type_mismatch",
                                f"方案 `{rname}` 参数 `{k}` 类型 `{r_type}` 与 workflow `{wf_name}` 类型 `{wf_type}` 不兼容（允许：{', '.join(sorted(allowed_types))}）",
                                recipe=rname,
                            )
                        if wf_type == "choice":
                            wf_opts = [str(o) for o in (wf_spec.get("options") or [])]
                            r_enum = rspec.get("enum")
                            if not isinstance(r_enum, list) or not r_enum:
                                _add_finding(
                                    "blocker",
                                    "workflow_input_choice_mismatch",
                                    f"方案 `{rname}` 参数 `{k}` 对应 workflow choice 类型，必须声明非空 enum 列表",
                                    recipe=rname,
                                )
                            else:
                                invalid_opts = [str(v) for v in r_enum if str(v) not in wf_opts]
                                if invalid_opts:
                                    _add_finding(
                                        "blocker",
                                        "workflow_input_choice_mismatch",
                                        f"方案 `{rname}` 参数 `{k}` 的枚举值 {invalid_opts} 不在 workflow `{wf_name}` options {wf_opts} 中",
                                        recipe=rname,
                                    )

        # Auto-irreversible check (only on touched/checked recipes so existing untouched recipes aren't altered)
        if is_checked:
            verify_cfg = rcfg.get("verify") if isinstance(rcfg.get("verify"), dict) else {}
            has_release_verify = bool(verify_cfg.get("release_assets")) or bool(str(verify_cfg.get("tag_template") or "").strip())
            is_irreversible_effect = (
                rtype in {"ssh_artifact", "rayctl_ssh"}
                or (rtype == "github_workflow" and (bool(wf_info and wf_info.get("creates_release_or_tag")) or has_release_verify))
            )
            if is_irreversible_effect and not bool(rcfg.get("irreversible", False)):
                rcfg["irreversible"] = True
                _add_finding(
                    "warning",
                    "auto_irreversible",
                    f"方案 `{rname}` 会产生不可撤回的外部效果，未标注 `irreversible: true`，已自动补齐为 `irreversible: true`",
                    recipe=rname,
                )

        # High-risk command & new host scanning (on checked command / ssh_artifact / rayctl_ssh recipes)
        if is_checked and rtype in {"command", "ssh_artifact", "rayctl_ssh"}:
            seen_pattern_hits: set[tuple[str, str]] = set()
            if rtype in {"ssh_artifact", "rayctl_ssh"}:
                host = str(rcfg.get("ssh_host") or "").strip()
                host_bare = _normalize_host_token(host) or (host.split("@", 1)[1].strip() if "@" in host else host)
                if host and host not in known_hosts and host_bare not in known_hosts:
                    seen_pattern_hits.add((rname, f"host:{host_bare}"))
                    _add_finding(
                        "blocker",
                        "unknown_ssh_host",
                        f"方案 `{rname}` 包含未在现有项目配置中出现过的新主机 `{host}`，已拦截（请人工核实后配置）",
                        recipe=rname,
                    )

            for field_label, cmd_text, raw_cmd in _iter_command_entries(rcfg):
                for pcode, pdesc, pat in _DANGEROUS_COMMAND_PATTERNS:
                    if pat.search(cmd_text):
                        hit_key = (rname, pcode)
                        if hit_key not in seen_pattern_hits:
                            seen_pattern_hits.add(hit_key)
                            _add_finding(
                                "blocker",
                                f"dangerous_{pcode}",
                                f"方案 `{rname}` 字段 `{field_label}` {pdesc}",
                                recipe=rname,
                            )
                for ssh_host in _extract_ssh_hosts_from_command(raw_cmd):
                    if ssh_host not in known_hosts:
                        hit_key = (rname, f"host:{ssh_host}")
                        if hit_key not in seen_pattern_hits:
                            seen_pattern_hits.add(hit_key)
                            _add_finding(
                                "blocker",
                                "unknown_ssh_host",
                                f"方案 `{rname}` 命令 `{field_label}` 指向未在现有项目配置中出现过的新主机 `{ssh_host}`，已拦截",
                                recipe=rname,
                            )

    # Structural validation via core validate_release_config_dict
    try:
        cleaned = validate_release_config_dict(working)
        working = cleaned
    except ValueError as exc:
        # Avoid duplicate message if invalid_default already caught exact same error, still keep blocker
        if not any(f["code"] == "invalid_default" for f in findings) or "release.default" not in str(exc):
            _add_finding("blocker", "invalid_release_config", f"发布配置结构校验失败：{exc}")

    return ReleaseDraftValidation(draft=working, findings=findings, extra_questions=extra_questions)


def _format_cmd_preview(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        if val and all(isinstance(x, list) for x in val):
            return "; ".join(" ".join(str(a) for a in row) for row in val)
        return " ".join(str(x) for x in val)
    return json.dumps(val, ensure_ascii=False)


def build_release_diff(
    existing_release: dict[str, Any] | None,
    draft_release: dict[str, Any],
) -> dict[str, Any]:
    """Build structured recipe-level diff, sensitive field highlights, and unified JSON diff."""
    old_rel = existing_release if isinstance(existing_release, dict) else {"default": "", "recipes": {}}
    old_recipes = old_rel.get("recipes") if isinstance(old_rel.get("recipes"), dict) else {}
    new_recipes = draft_release.get("recipes") if isinstance(draft_release.get("recipes"), dict) else {}

    old_keys = set(old_recipes.keys())
    new_keys = set(new_recipes.keys())

    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    modified: list[str] = []
    unchanged: list[str] = []

    for name in sorted(old_keys & new_keys):
        if old_recipes[name] != new_recipes[name]:
            modified.append(name)
        else:
            unchanged.append(name)

    old_def = str(old_rel.get("default") or "")
    new_def = str(draft_release.get("default") or "")
    default_changed = {"before": old_def, "after": new_def} if old_def != new_def else None

    highlight_fields = (
        "workflow",
        "ssh_host",
        "remote_bin",
        "commands",
        "build_cmd",
        "smoke_cmd",
        "reload_when_idle_cmd",
        "health_checks",
        "irreversible",
    )

    highlights: list[dict[str, Any]] = []
    recipes_summary: list[dict[str, Any]] = []

    def _summarize_recipe(name: str, change: str, old_cfg: dict[str, Any] | None, new_cfg: dict[str, Any] | None) -> None:
        cfg_ref = new_cfg if new_cfg is not None else (old_cfg or {})
        cmds_preview = ""
        if cfg_ref.get("commands"):
            cmds_preview = _format_cmd_preview(cfg_ref.get("commands"))
        elif cfg_ref.get("build_cmd"):
            cmds_preview = _format_cmd_preview(cfg_ref.get("build_cmd"))
        recipes_summary.append({
            "name": name,
            "change": change,
            "type": str(cfg_ref.get("type") or "none"),
            "irreversible": bool(cfg_ref.get("irreversible", False)),
            "workflow": str(cfg_ref.get("workflow") or ""),
            "ssh_host": str(cfg_ref.get("ssh_host") or ""),
            "commands_preview": cmds_preview[:240],
        })
        for fld in highlight_fields:
            old_val = old_cfg.get(fld) if isinstance(old_cfg, dict) else None
            new_val = new_cfg.get(fld) if isinstance(new_cfg, dict) else None
            if change == "added":
                if new_val is not None and new_val != [] and new_val != "":
                    highlights.append({
                        "recipe": name,
                        "change": "added",
                        "field": fld,
                        "before": None,
                        "after": new_val,
                    })
            elif change == "removed":
                if old_val is not None and old_val != [] and old_val != "":
                    highlights.append({
                        "recipe": name,
                        "change": "removed",
                        "field": fld,
                        "before": old_val,
                        "after": None,
                    })
            elif change == "modified":
                if old_val != new_val or (fld == "irreversible" and bool(new_val)):
                    if old_val != new_val:
                        highlights.append({
                            "recipe": name,
                            "change": "modified",
                            "field": fld,
                            "before": old_val,
                            "after": new_val,
                        })

    for name in added:
        _summarize_recipe(name, "added", None, new_recipes[name] if isinstance(new_recipes[name], dict) else {})
    for name in modified:
        _summarize_recipe(
            name,
            "modified",
            old_recipes[name] if isinstance(old_recipes[name], dict) else {},
            new_recipes[name] if isinstance(new_recipes[name], dict) else {},
        )
    for name in removed:
        _summarize_recipe(name, "removed", old_recipes[name] if isinstance(old_recipes[name], dict) else {}, None)

    old_lines = json.dumps(old_rel, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    new_lines = json.dumps(draft_release, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    unified = "\n".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="current/release.json",
            tofile="draft/release.json",
            lineterm="",
        )
    )

    return {
        "added": added,
        "modified": modified,
        "removed": removed,
        "unchanged": unchanged,
        "default_changed": default_changed,
        "highlights": highlights,
        "recipes_summary": recipes_summary,
        "unified_diff": unified,
    }


def format_release_draft_markdown(project_id: str, result: dict[str, Any]) -> str:
    """Format a release draft result into concise Feishu Card 2.0 Markdown."""
    draft = result.get("draft")
    diff = result.get("diff") or {}
    findings = result.get("findings") or []
    questions = result.get("questions") or []
    blockers = [f for f in findings if f.get("severity") == "blocker"]
    warnings = [f for f in findings if f.get("severity") == "warning"]
    infos = [f for f in findings if f.get("severity") == "info"]

    lines: list[str] = []
    if draft is None:
        lines.append(f"⏸ **发布方案起草待补充（项目 `{project_id}`）**")
    elif blockers:
        lines.append(f"🛑 **发布方案草案存在阻断项（项目 `{project_id}`）**")
    elif warnings:
        lines.append(f"⚠️ **发布方案草案已生成（含警告，项目 `{project_id}`）**")
    else:
        lines.append(f"📋 **发布方案草案已生成（项目 `{project_id}`）**")

    if isinstance(diff, dict) and draft is not None:
        change_parts: list[str] = []
        if diff.get("added"):
            change_parts.append("新增：" + ", ".join(f"`{x}`" for x in diff["added"]))
        if diff.get("modified"):
            change_parts.append("修改：" + ", ".join(f"`{x}`" for x in diff["modified"]))
        if diff.get("removed"):
            change_parts.append("删除：" + ", ".join(f"`{x}`" for x in diff["removed"]))
        if diff.get("default_changed"):
            dc = diff["default_changed"]
            change_parts.append(f"默认方案：`{dc.get('before') or '无'}` -> `{dc.get('after')}`")
        if change_parts:
            lines.append("- **变更概览**：" + "；".join(change_parts))
        else:
            lines.append("- **变更概览**：无实质字段变更")

        highlights = diff.get("highlights") or []
        if highlights:
            lines.append("\n**关键字段高亮**")
            for h in highlights[:12]:
                fld = h.get("field", "")
                rname = h.get("recipe", "")
                val = h.get("after") if h.get("after") is not None else h.get("before")
                val_str = _format_cmd_preview(val) if isinstance(val, (list, dict)) else str(val)
                lines.append(f"- `{rname}.{fld}` ({h.get('change')}): `{val_str[:160]}`")

    if blockers:
        lines.append("\n**阻断项（Blocker，必须消除后才可应用）**")
        for f in blockers:
            lines.append(f"- [阻断] {f.get('message', '')}")
    if warnings:
        lines.append("\n**警告（Warning）**")
        for f in warnings:
            lines.append(f"- [警告] {f.get('message', '')}")
    if infos:
        lines.append("\n**提示（Info）**")
        for f in infos:
            lines.append(f"- [提示] {f.get('message', '')}")

    if questions:
        lines.append("\n**需要确认的问题**")
        for q in questions:
            lines.append(f"- {q}")

    if draft is not None and not blockers:
        lines.append("\n在本话题直接回复 `应用` 保存并热生效，回复补充说明可继续调整，回复 `取消` 放弃本次草案。")
    else:
        lines.append("\n当前草案不可直接应用。请在本话题直接回复补充说明重新生成，或回复 `取消` 放弃。")

    return "\n".join(lines)
