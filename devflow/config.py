"""Configuration loader and secret-safe .env reader."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import yaml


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
    mode: str = "read_only"
    service_tier: str = ""

    @property
    def display_name(self) -> str:
        return self.name or self.role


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


@dataclass(frozen=True)
class PipelineConfig:
    require_plan_approval: bool = True
    max_rework: int = 2
    merge_method: str = "squash"
    abort_on_empty_diff: bool = True
    abort_on_identical_diff: bool = True
    codex_backend: str = "exec"  # exec | app_server
    plan_review: bool = False


@dataclass(frozen=True)
class FeishuConfig:
    chat_id: str
    owner_open_id: str
    require_mention: bool
    bots: dict[str, BotConfig]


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


def load_config(path: str | Path = "~/dev/devflow/config.yaml") -> AppConfig:
    cfg_path = _expand(str(path))
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

    bots = {
        role: BotConfig(role=role, name=b["name"], env_file=_expand(b["env_file"]))
        for role, b in raw["feishu"]["bots"].items()
    }
    feishu = FeishuConfig(
        chat_id=raw["feishu"]["chat_id"],
        owner_open_id=raw["feishu"]["owner_open_id"],
        require_mention=bool(raw["feishu"].get("require_mention", True)),
        bots=bots,
    )
    roles = {}
    for role, r in raw["roles"].items():
        t_sec = int(r.get("timeout_sec", 1200))
        idle_sec = int(r.get("idle_timeout_sec", 180))
        hb_sec = int(r.get("heartbeat_sec", 180))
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
                system_prompt=str(f.get("system_prompt", "")), mode=str(f.get("mode", "read_only")),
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
            system_prompt=str(r.get("system_prompt", "")), mode=str(r.get("mode", "workspace_write" if role == "dev" else "read_only")),
            service_tier=str(r.get("service_tier", "")),
        )
    p_raw = raw.get("pipeline", {})
    codex_backend = str(p_raw.get("codex_backend", "exec")).strip().lower() or "exec"
    if codex_backend not in {"exec", "app_server"}:
        codex_backend = "exec"
    pipeline = PipelineConfig(
        require_plan_approval=bool(p_raw.get("require_plan_approval", True)),
        max_rework=int(p_raw.get("max_rework", 2)),
        merge_method=str(p_raw.get("merge_method", "squash")),
        abort_on_empty_diff=bool(p_raw.get("abort_on_empty_diff", True)),
        abort_on_identical_diff=bool(p_raw.get("abort_on_identical_diff", True)),
        codex_backend=codex_backend,
        plan_review=bool(p_raw.get("plan_review", False)),
    )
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
            deploy=dict(p.get("deploy", {"type": "none"})),
            default_workflow=str(p.get("default_workflow", "standard_delivery")),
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
