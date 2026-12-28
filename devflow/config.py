"""Configuration loader and secret-safe .env reader."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any
import yaml

log = logging.getLogger("devflow.config")


@dataclass(frozen=True)
class BotConfig:
    role: str
    name: str
    env_file: Path

    def load_credentials(self) -> tuple[str, str]:
        """Read FEISHU_APP_ID / FEISHU_APP_SECRET on demand without caching secrets on disk."""
        if not self.env_file.is_file():
            raise FileNotFoundError(f"Bot '{self.role}' credential file not found: {self.env_file}")
        entries: dict[str, str] = {}
        for line in self.env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, val = stripped.partition("=")
            key = key.strip()
            if key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
                entries[key] = val.strip().strip("'\"")
        if "FEISHU_APP_ID" not in entries or "FEISHU_APP_SECRET" not in entries:
            raise ValueError(f"Missing FEISHU_APP_ID/FEISHU_APP_SECRET in {self.env_file}")
        return entries["FEISHU_APP_ID"], entries["FEISHU_APP_SECRET"]


STAGE_ACCESS: dict[str, str] = {
    "supervisor": "read_only",
    "triage": "read_only",
    "plan_reviewer": "read_only",
    "dev": "workspace_write",
    "audit": "read_only",
    "release": "workspace_write",
}


def required_access_for_role(role_id: str, *, fallback_mode: str = "read_only") -> str:
    """Return the access level required by the pipeline stage for a role."""
    rid = str(role_id or "").strip()
    if rid in STAGE_ACCESS:
        return STAGE_ACCESS[rid]
    return "workspace_write" if fallback_mode == "workspace_write" else "read_only"


def effective_access(role_id: str, mode: str) -> str:
    """Return the effective runtime access level for `(role_id, mode)`."""
    rid = str(role_id or "").strip()
    m = str(mode or "").strip()
    if rid not in STAGE_ACCESS:
        return "workspace_write" if m == "workspace_write" else "read_only"
    req = STAGE_ACCESS[rid]
    if req == "read_only":
        return "read_only"
    if rid == "dev":
        return "blocked" if m == "read_only" else "workspace_write"
    # release runs acceptance in isolated worktree (writable); legacy read_only only warns
    return "workspace_write"


def is_access_conflict(role_id: str, mode: str) -> bool:
    """Return True when configured role mode blocks execution at runtime."""
    return str(role_id or "").strip() == "dev" and str(mode or "").strip() == "read_only"


@dataclass(frozen=True)
class RoleConfig:
    role: str
    cli: str          # agy | codex | claude
    model: str
    effort: str       # low | medium | high | xhigh | max
    timeout_sec: int = 1200
    idle_timeout_sec: int = 180
    heartbeat_sec: int = 180
    fallback: tuple["RoleConfig", ...] = ()
    name: str = ""
    description: str = ""
    system_prompt: str = ""
    mode: str = ""
    service_tier: str = ""

    def __post_init__(self) -> None:
        if not self.mode:
            default_mode = "workspace_write" if self.role in {"dev", "release"} else "read_only"
            object.__setattr__(self, "mode", default_mode)

    @property
    def display_name(self) -> str:
        return self.name or self.role


DEFAULT_ISSUE_LABELS: tuple[str, ...] = ("devflow",)
DEFAULT_ISSUE_TITLE_PREFIX: str = "[devflow]"
DEFAULT_ISSUE_IGNORE_LABELS: tuple[str, ...] = ("wontfix", "duplicate", "invalid", "hold")
DEFAULT_ISSUE_PLAN_CONCURRENCY: int = 3


@dataclass(frozen=True)
class GitHubIssuesConfig:
    enabled: bool = False
    labels: tuple[str, ...] = DEFAULT_ISSUE_LABELS
    title_prefix: str = DEFAULT_ISSUE_TITLE_PREFIX
    ignore_labels: tuple[str, ...] = DEFAULT_ISSUE_IGNORE_LABELS
    allowed_authors: tuple[str, ...] = ()
    poll_interval_sec: int = 300
    require_approval: bool = True
    auto_close: bool = True
    comment_on_issue: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "labels": list(self.labels),
            "title_prefix": self.title_prefix,
            "ignore_labels": list(self.ignore_labels),
            "allowed_authors": list(self.allowed_authors),
            "poll_interval_sec": self.poll_interval_sec,
            "require_approval": self.require_approval,
            "auto_close": self.auto_close,
            "comment_on_issue": self.comment_on_issue,
        }


@dataclass(frozen=True)
class ProjectConfig:
    id: str
    label: str
    aliases: tuple[str, ...]
    repository: str
    default_branch: str
    stack: str
    description: str
    test_commands: tuple[tuple[str, ...], ...]
    deploy: dict[str, Any] = field(default_factory=dict)
    default_workflow: str = "standard_delivery"
    setup_commands: tuple[tuple[str, ...], ...] = ()
    shared_links: tuple[dict[str, str], ...] = ()
    sensitive_paths: tuple[str, ...] = ()
    github_issues: GitHubIssuesConfig = field(default_factory=GitHubIssuesConfig)
    release: dict[str, Any] = field(default_factory=dict)
    has_explicit_release: bool = False
    max_dev_concurrency: int = 0

    def __post_init__(self) -> None:
        from .release import normalize_project_release_and_deploy

        raw_release = self.release if isinstance(self.release, dict) else {}
        raw_deploy = self.deploy if isinstance(self.deploy, dict) else {}
        is_mapped_legacy = (
            not self.has_explicit_release
            and isinstance(raw_release, dict)
            and raw_release.get("default") == "legacy"
            and isinstance(raw_release.get("recipes"), dict)
            and set(raw_release["recipes"].keys()) == {"legacy"}
        )
        if is_mapped_legacy:
            legacy_deploy = dict(raw_deploy) if raw_deploy else dict(raw_release["recipes"]["legacy"])
            legacy_deploy.setdefault("type", "none")
            norm_release = {"default": "legacy", "recipes": {"legacy": dict(legacy_deploy)}}
            object.__setattr__(self, "release", norm_release)
            object.__setattr__(self, "deploy", legacy_deploy)
            object.__setattr__(self, "has_explicit_release", False)
            return
        norm_release, compat_deploy, has_explicit = normalize_project_release_and_deploy(
            raw_release if raw_release else None,
            raw_deploy if raw_deploy else None,
        )
        object.__setattr__(self, "release", norm_release)
        object.__setattr__(self, "deploy", compat_deploy)
        object.__setattr__(self, "has_explicit_release", bool(has_explicit or self.has_explicit_release))


@dataclass(frozen=True)
class TierOverrideConfig:
    supervisor_cli: str | None = None
    supervisor_model: str | None = None
    supervisor_effort: str | None = None
    plan_review: bool | None = None
    dev_effort: str | None = None
    audit_mode: str | None = None       # full | diff_only
    audit_cli: str | None = None
    audit_model: str | None = None
    audit_effort: str | None = None
    release_model: str | None = None
    release_effort: str | None = None
    effort_preset: str | None = None    # heavy | fast | None


DEFAULT_ESCALATION_TEST_PATH_GLOBS: tuple[str, ...] = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*.test.ts",
    "**/*.test.js",
    "**/*.spec.ts",
    "**/*.spec.js",
)


@dataclass(frozen=True)
class EscalationConfig:
    max_files_S: int = 3
    max_lines_S: int = 120
    max_files_M: int = 10
    max_lines_M: int = 600
    escalated_effort_preset: str | None = None
    test_path_globs: tuple[str, ...] = DEFAULT_ESCALATION_TEST_PATH_GLOBS


@dataclass(frozen=True)
class PipelineConfig:
    require_plan_approval: bool = True
    max_rework: int = 2
    max_conflict_rework: int = 4
    merge_method: str = "squash"
    abort_on_empty_diff: bool = True
    abort_on_identical_diff: bool = True
    codex_backend: str = "exec"  # exec | app_server
    plan_review: bool = False
    triage: bool = False
    tiers: dict[str, TierOverrideConfig] = field(default_factory=dict)
    escalation: EscalationConfig = field(default_factory=EscalationConfig)
    issue_plan_concurrency: int = DEFAULT_ISSUE_PLAN_CONCURRENCY
    pool_cooldown_default_sec: int = 900
    pool_cooldown_buffer_sec: int = 60
    pool_cooldown_max_sec: int = 86400


FEISHU_NOTIFY_MODES: tuple[str, ...] = ("concise", "verbose")


@dataclass(frozen=True)
class FeishuConfig:
    chat_id: str
    owner_open_id: str
    require_mention: bool
    bots: dict[str, BotConfig]
    notify_mode: str = "concise"

    def __post_init__(self) -> None:
        if not isinstance(self.notify_mode, str):
            raise ValueError(
                f"feishu.notify_mode must be one of {FEISHU_NOTIFY_MODES}, got: {self.notify_mode!r}"
            )
        mode = self.notify_mode.strip().lower()
        if mode not in FEISHU_NOTIFY_MODES:
            raise ValueError(
                f"feishu.notify_mode must be one of {FEISHU_NOTIFY_MODES}, got: {self.notify_mode!r}"
            )
        object.__setattr__(self, "notify_mode", mode)


@dataclass(frozen=True)
class ProxyConfig:
    http_proxy: str = ""
    https_proxy: str = ""
    all_proxy: str = ""
    no_proxy: str = ""

    def as_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.http_proxy:
            env["http_proxy"] = self.http_proxy
            env["HTTP_PROXY"] = self.http_proxy
        if self.https_proxy:
            env["https_proxy"] = self.https_proxy
            env["HTTPS_PROXY"] = self.https_proxy
        if self.all_proxy:
            env["all_proxy"] = self.all_proxy
            env["ALL_PROXY"] = self.all_proxy
        if self.no_proxy:
            env["no_proxy"] = self.no_proxy
            env["NO_PROXY"] = self.no_proxy
        return env


@dataclass(frozen=True)
class WebConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8787
    auth_token_file: Path | None = None
    require_auth_local: bool = False
    public_url: str = ""
    allowed_origins: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    env_path: str
    proxy: ProxyConfig
    feishu: FeishuConfig
    roles: dict[str, RoleConfig]
    effort_presets: dict[str, dict[str, str]]
    pipeline: PipelineConfig
    projects: dict[str, ProjectConfig]
    workflows: dict[str, Any] = field(default_factory=dict)
    web: WebConfig = field(default_factory=WebConfig)
    config_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def repos_dir(self) -> Path:
        return self.data_dir / "repos"

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def memory_dir(self) -> Path:
        return self.data_dir / "memory"

    @property
    def web_token_path(self) -> Path:
        return self.web.auth_token_file or (self.data_dir / "bots" / "web_token")

    def role_with_preset(self, role: str, preset: str | None = None) -> RoleConfig:
        base = self.roles[role]
        if preset and preset in self.effort_presets and role in self.effort_presets[preset]:
            return RoleConfig(
                role=base.role,
                cli=base.cli,
                model=base.model,
                effort=self.effort_presets[preset][role],
                timeout_sec=base.timeout_sec,
                idle_timeout_sec=base.idle_timeout_sec,
                heartbeat_sec=base.heartbeat_sec,
                fallback=base.fallback,
                name=base.name, description=base.description, system_prompt=base.system_prompt, mode=base.mode,
                service_tier=base.service_tier,
            )
        return base

    def match_project_hint(self, text: str) -> str | None:
        lower = text.lower()
        for pid, proj in self.projects.items():
            for alias in proj.aliases:
                if alias.lower() in lower:
                    return pid
        return None


def _expand(p: str) -> Path:
    return Path(p).expanduser().resolve()


def resolve_tier_policy(cfg: AppConfig, tier: str) -> TierOverrideConfig:
    """Resolve effective tier policy by merging built-in S/M/L defaults with cfg.pipeline.tiers."""
    t = str(tier or "M").strip().upper()
    if t not in {"S", "M", "L"}:
        t = "M"
    custom = cfg.pipeline.tiers.get(t)
    if t == "S":
        sup_model = custom.supervisor_model if custom and custom.supervisor_model else None
        if custom and custom.supervisor_cli:
            sup_cli: str | None = custom.supervisor_cli
        elif sup_model and "triage" in cfg.roles:
            sup_cli = cfg.roles["triage"].cli
        else:
            sup_cli = None
        return TierOverrideConfig(
            supervisor_cli=sup_cli,
            supervisor_model=sup_model,
            supervisor_effort=custom.supervisor_effort if custom and custom.supervisor_effort else None,
            plan_review=custom.plan_review if custom and custom.plan_review is not None else False,
            dev_effort=custom.dev_effort if custom and custom.dev_effort else "medium",
            audit_mode=custom.audit_mode if custom and custom.audit_mode else "diff_only",
            audit_cli=custom.audit_cli if custom and custom.audit_cli else None,
            audit_model=custom.audit_model if custom and custom.audit_model else None,
            audit_effort=custom.audit_effort if custom and custom.audit_effort else None,
            release_model=custom.release_model if custom and custom.release_model else None,
            release_effort=custom.release_effort if custom and custom.release_effort else None,
            effort_preset=custom.effort_preset if custom and custom.effort_preset is not None else None,
        )
    if t == "L":
        return TierOverrideConfig(
            supervisor_cli=custom.supervisor_cli if custom and custom.supervisor_cli else None,
            supervisor_model=custom.supervisor_model if custom and custom.supervisor_model else None,
            supervisor_effort=custom.supervisor_effort if custom and custom.supervisor_effort else None,
            plan_review=custom.plan_review if custom and custom.plan_review is not None else True,
            dev_effort=custom.dev_effort if custom and custom.dev_effort else None,
            audit_mode=custom.audit_mode if custom and custom.audit_mode else "full",
            audit_cli=custom.audit_cli if custom and custom.audit_cli else None,
            audit_model=custom.audit_model if custom and custom.audit_model else None,
            audit_effort=custom.audit_effort if custom and custom.audit_effort else None,
            release_model=custom.release_model if custom and custom.release_model else None,
            release_effort=custom.release_effort if custom and custom.release_effort else None,
            effort_preset=custom.effort_preset if custom and custom.effort_preset is not None else "heavy",
        )
    return TierOverrideConfig(
        supervisor_cli=custom.supervisor_cli if custom and custom.supervisor_cli else None,
        supervisor_model=custom.supervisor_model if custom and custom.supervisor_model else None,
        supervisor_effort=custom.supervisor_effort if custom and custom.supervisor_effort else None,
        plan_review=custom.plan_review if custom and custom.plan_review is not None else False,
        dev_effort=custom.dev_effort if custom and custom.dev_effort else None,
        audit_mode=custom.audit_mode if custom and custom.audit_mode else "full",
        audit_cli=custom.audit_cli if custom and custom.audit_cli else None,
        audit_model=custom.audit_model if custom and custom.audit_model else None,
        audit_effort=custom.audit_effort if custom and custom.audit_effort else None,
        release_model=custom.release_model if custom and custom.release_model else None,
        release_effort=custom.release_effort if custom and custom.release_effort else None,
        effort_preset=custom.effort_preset if custom and custom.effort_preset is not None else None,
    )


def _parse_github_issues_config(pid: str, raw_gi: Any) -> GitHubIssuesConfig:
    if not isinstance(raw_gi, dict):
        return GitHubIssuesConfig()

    def _str_tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        if key not in raw_gi or raw_gi[key] is None:
            return default
        val = raw_gi[key]
        if isinstance(val, (list, tuple)):
            return tuple(str(x).strip() for x in val if str(x).strip())
        if isinstance(val, str):
            return tuple(x.strip() for x in val.split(",") if x.strip())
        return default

    labels = _str_tuple("labels", DEFAULT_ISSUE_LABELS)
    ignore_labels = _str_tuple("ignore_labels", DEFAULT_ISSUE_IGNORE_LABELS)
    allowed_authors = _str_tuple("allowed_authors", ())
    if "title_prefix" in raw_gi and raw_gi["title_prefix"] is not None:
        title_prefix = str(raw_gi["title_prefix"]).strip()
    else:
        title_prefix = DEFAULT_ISSUE_TITLE_PREFIX

    try:
        poll_interval_sec = max(30, int(raw_gi.get("poll_interval_sec", 300)))
    except (TypeError, ValueError):
        poll_interval_sec = 300

    enabled = bool(raw_gi.get("enabled", False))
    if enabled and not labels and not title_prefix:
        log.warning(
            "Project '%s' has github_issues.enabled=true but both labels and title_prefix are empty; "
            "disabling GitHub Issues sync for safety.",
            pid,
        )
        enabled = False

    return GitHubIssuesConfig(
        enabled=enabled,
        labels=labels,
        title_prefix=title_prefix,
        ignore_labels=ignore_labels,
        allowed_authors=allowed_authors,
        poll_interval_sec=poll_interval_sec,
        require_approval=bool(raw_gi.get("require_approval", True)),
        auto_close=bool(raw_gi.get("auto_close", True)),
        comment_on_issue=bool(raw_gi.get("comment_on_issue", True)),
    )


def load_config(path: str | Path = "~/dev/devflow/config.yaml") -> AppConfig:
    cfg_path = _expand(str(path))
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

    bots = {
        role: BotConfig(role=role, name=b["name"], env_file=_expand(b["env_file"]))
        for role, b in raw["feishu"]["bots"].items()
    }
    raw_notify_mode = raw["feishu"].get("notify_mode")
    notify_mode = "concise" if raw_notify_mode is None else raw_notify_mode
    feishu = FeishuConfig(
        chat_id=raw["feishu"]["chat_id"],
        owner_open_id=raw["feishu"]["owner_open_id"],
        require_mention=bool(raw["feishu"].get("require_mention", True)),
        bots=bots,
        notify_mode=notify_mode,
    )
    roles = {}
    for role, r in raw["roles"].items():
        t_sec = int(r.get("timeout_sec", 1200))
        idle_sec = int(r.get("idle_timeout_sec", 180))
        hb_sec = int(r.get("heartbeat_sec", 180))
        default_role_mode = "workspace_write" if role in {"dev", "release"} else "read_only"
        resolved_role_mode = str(r.get("mode", default_role_mode))
        fb = tuple(
            RoleConfig(
                role=role,
                cli=f["cli"],
                model=f["model"],
                effort=f["effort"],
                timeout_sec=int(f.get("timeout_sec", t_sec)),
                idle_timeout_sec=int(f.get("idle_timeout_sec", idle_sec)),
                heartbeat_sec=int(f.get("heartbeat_sec", hb_sec)),
                name=str(f.get("name", role)), description=str(f.get("description", "")),
                system_prompt=str(f.get("system_prompt", "")), mode=str(f.get("mode", resolved_role_mode)),
                service_tier=str(f.get("service_tier", r.get("service_tier", ""))),
            )
            for f in (r.get("fallback") or [])
        )
        roles[role] = RoleConfig(
            role=role,
            cli=r["cli"],
            model=r["model"],
            effort=r["effort"],
            timeout_sec=t_sec,
            idle_timeout_sec=idle_sec,
            heartbeat_sec=hb_sec,
            fallback=fb,
            name=str(r.get("name", "")), description=str(r.get("description", "")),
            system_prompt=str(r.get("system_prompt", "")), mode=resolved_role_mode,
            service_tier=str(r.get("service_tier", "")),
        )
    p_raw = raw.get("pipeline", {}) or {}
    raw_issue_concurrency: Any = None
    if "issue_plan_concurrency" in p_raw and p_raw["issue_plan_concurrency"] is not None:
        raw_issue_concurrency = p_raw["issue_plan_concurrency"]
    else:
        top_gi = raw.get("github_issues")
        if isinstance(top_gi, dict) and "max_workers" in top_gi and top_gi["max_workers"] is not None:
            raw_issue_concurrency = top_gi["max_workers"]
    if raw_issue_concurrency is None:
        issue_plan_concurrency = DEFAULT_ISSUE_PLAN_CONCURRENCY
    elif isinstance(raw_issue_concurrency, bool) or not isinstance(raw_issue_concurrency, int) or raw_issue_concurrency < 1:
        raise ValueError(
            f"pipeline.issue_plan_concurrency must be a positive integer (>= 1), got: {raw_issue_concurrency!r}"
        )
    else:
        issue_plan_concurrency = raw_issue_concurrency
    codex_backend = str(p_raw.get("codex_backend", "exec")).strip().lower() or "exec"
    if codex_backend not in {"exec", "app_server"}:
        codex_backend = "exec"
    tiers_parsed: dict[str, TierOverrideConfig] = {}
    for tier_key, t_val in (p_raw.get("tiers") or {}).items():
        if not isinstance(t_val, dict):
            continue
        tier_name = str(tier_key).strip().upper()
        if tier_name not in {"S", "M", "L"}:
            continue
        raw_audit_mode = str(t_val.get("audit_mode") or "").strip().lower() or None
        if raw_audit_mode not in {None, "full", "diff_only"}:
            raw_audit_mode = None
        raw_preset = t_val.get("effort_preset")
        effort_preset = str(raw_preset).strip().lower() if raw_preset is not None and str(raw_preset).strip() else None
        tiers_parsed[tier_name] = TierOverrideConfig(
            supervisor_cli=str(t_val["supervisor_cli"]).strip() if t_val.get("supervisor_cli") else None,
            supervisor_model=str(t_val["supervisor_model"]).strip() if t_val.get("supervisor_model") else None,
            supervisor_effort=str(t_val["supervisor_effort"]).strip() if t_val.get("supervisor_effort") else None,
            plan_review=bool(t_val["plan_review"]) if t_val.get("plan_review") is not None else None,
            dev_effort=str(t_val["dev_effort"]).strip() if t_val.get("dev_effort") else None,
            audit_mode=raw_audit_mode,
            audit_cli=str(t_val["audit_cli"]).strip() if t_val.get("audit_cli") else None,
            audit_model=str(t_val["audit_model"]).strip() if t_val.get("audit_model") else None,
            audit_effort=str(t_val["audit_effort"]).strip() if t_val.get("audit_effort") else None,
            release_model=str(t_val["release_model"]).strip() if t_val.get("release_model") else None,
            release_effort=str(t_val["release_effort"]).strip() if t_val.get("release_effort") else None,
            effort_preset=effort_preset,
        )
    esc_raw = p_raw.get("escalation") or {}
    raw_esc_preset = esc_raw.get("escalated_effort_preset")
    escalated_effort_preset = (
        str(raw_esc_preset).strip().lower()
        if raw_esc_preset is not None and str(raw_esc_preset).strip()
        else None
    )
    if "test_path_globs" in esc_raw and esc_raw["test_path_globs"] is not None:
        raw_test_globs = esc_raw["test_path_globs"]
        if isinstance(raw_test_globs, (list, tuple)):
            test_path_globs = tuple(str(x).strip() for x in raw_test_globs if str(x).strip())
        elif isinstance(raw_test_globs, str):
            test_path_globs = (raw_test_globs.strip(),) if raw_test_globs.strip() else ()
        else:
            test_path_globs = DEFAULT_ESCALATION_TEST_PATH_GLOBS
    else:
        test_path_globs = DEFAULT_ESCALATION_TEST_PATH_GLOBS
    escalation = EscalationConfig(
        max_files_S=int(esc_raw.get("max_files_S", 3)),
        max_lines_S=int(esc_raw.get("max_lines_S", 120)),
        max_files_M=int(esc_raw.get("max_files_M", 10)),
        max_lines_M=int(esc_raw.get("max_lines_M", 600)),
        escalated_effort_preset=escalated_effort_preset,
        test_path_globs=test_path_globs,
    )
    def _parse_int_opt(val: Any, default: int, *, min_val: int = 1) -> int:
        if val is None or isinstance(val, bool):
            return default
        try:
            parsed = int(val)
        except (TypeError, ValueError):
            return default
        return parsed if parsed >= min_val else default

    raw_max_conflict = p_raw.get("max_conflict_rework")
    if raw_max_conflict is None:
        max_conflict_rework = 4
    elif isinstance(raw_max_conflict, bool) or not isinstance(raw_max_conflict, int) or raw_max_conflict < 0:
        raise ValueError(
            f"pipeline.max_conflict_rework must be a non-negative integer (>= 0), got: {raw_max_conflict!r}"
        )
    else:
        max_conflict_rework = raw_max_conflict

    pipeline = PipelineConfig(
        require_plan_approval=bool(p_raw.get("require_plan_approval", True)),
        max_rework=int(p_raw.get("max_rework", 2)),
        max_conflict_rework=max_conflict_rework,
        merge_method=str(p_raw.get("merge_method", "squash")),
        abort_on_empty_diff=bool(p_raw.get("abort_on_empty_diff", True)),
        abort_on_identical_diff=bool(p_raw.get("abort_on_identical_diff", True)),
        codex_backend=codex_backend,
        plan_review=bool(p_raw.get("plan_review", False)),
        triage=bool(p_raw.get("triage", False)),
        tiers=tiers_parsed,
        escalation=escalation,
        issue_plan_concurrency=issue_plan_concurrency,
        pool_cooldown_default_sec=_parse_int_opt(p_raw.get("pool_cooldown_default_sec"), 900, min_val=1),
        pool_cooldown_buffer_sec=_parse_int_opt(p_raw.get("pool_cooldown_buffer_sec"), 60, min_val=0),
        pool_cooldown_max_sec=_parse_int_opt(p_raw.get("pool_cooldown_max_sec"), 86400, min_val=1),
    )
    def _parse_project_dev_concurrency(pid_key: str, raw_val: Any) -> int:
        if raw_val is None:
            return 0
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 0:
            raise ValueError(
                f"projects.{pid_key}.max_dev_concurrency must be a non-negative integer (>= 0), got: {raw_val!r}"
            )
        return raw_val

    projects = {
        pid: ProjectConfig(
            id=pid,
            label=p.get("label", pid),
            aliases=tuple(p.get("aliases", [pid])),
            repository=p["repository"],
            default_branch=p.get("default_branch", "main"),
            stack=p.get("stack", ""),
            description=p.get("description", ""),
            test_commands=tuple(tuple(cmd) for cmd in p.get("test_commands", [])),
            setup_commands=tuple(
                tuple(str(x) for x in cmd)
                for cmd in (p.get("setup_commands") or [])
                if isinstance(cmd, (list, tuple))
            ),
            shared_links=tuple(
                {"source": str(item["source"]), "target": str(item["target"])}
                for item in (p.get("shared_links") or [])
                if isinstance(item, dict)
                and item.get("source") is not None
                and item.get("target") is not None
                and str(item.get("source")).strip()
                and str(item.get("target")).strip()
            ),
            sensitive_paths=tuple(
                str(x).strip()
                for x in (p.get("sensitive_paths") or [])
                if str(x).strip()
            ),
            deploy=dict(p.get("deploy", {"type": "none"})) if p.get("deploy") is not None else {"type": "none"},
            release=dict(p.get("release")) if isinstance(p.get("release"), dict) else {},
            has_explicit_release=bool(isinstance(p.get("release"), dict) and p["release"].get("recipes")),
            default_workflow=str(p.get("default_workflow", "standard_delivery")),
            github_issues=_parse_github_issues_config(pid, p.get("github_issues")),
            max_dev_concurrency=_parse_project_dev_concurrency(pid, p.get("max_dev_concurrency")),
        )
        for pid, p in raw["projects"].items()
    }
    px_raw = raw.get("proxy", {}) or {}
    proxy = ProxyConfig(
        http_proxy=str(px_raw.get("http_proxy", "")),
        https_proxy=str(px_raw.get("https_proxy", "")),
        all_proxy=str(px_raw.get("all_proxy", "")),
        no_proxy=str(px_raw.get("no_proxy", "")),
    )
    web_raw = raw.get("web", {}) or {}
    token_file = web_raw.get("auth_token_file")
    allowed_origins = tuple(
        str(x).strip()
        for x in (web_raw.get("allowed_origins") or [])
        if str(x).strip()
    )
    allowed_hosts = tuple(
        str(x).strip()
        for x in (web_raw.get("allowed_hosts") or [])
        if str(x).strip()
    )
    web = WebConfig(
        enabled=bool(web_raw.get("enabled", True)),
        host=str(web_raw.get("host", "0.0.0.0")),
        port=int(web_raw.get("port", 8787)),
        auth_token_file=_expand(str(token_file)) if token_file else None,
        require_auth_local=bool(web_raw.get("require_auth_local", False)),
        public_url=str(web_raw.get("public_url", "")),
        allowed_origins=allowed_origins,
        allowed_hosts=allowed_hosts,
    )
    from .workflows import load_workflows
    return AppConfig(
        data_dir=_expand(raw.get("data_dir", str(cfg_path.parent))),
        env_path=raw.get("env_path", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        proxy=proxy,
        feishu=feishu,
        roles=roles,
        effort_presets=dict(raw.get("effort_presets", {})),
        pipeline=pipeline,
        projects=projects,
        workflows=load_workflows(raw.get("workflows")),
        web=web,
        config_path=cfg_path,
    )
