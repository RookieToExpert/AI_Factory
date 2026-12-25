"""Human-editable three-layer Markdown memory store."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
from typing import Iterable

from .safe_files import (
    InvalidFileTargetError,
    PathBoundaryError,
    resolve_safe_file,
    resolve_safe_write_target,
)

log = logging.getLogger("devflow.memory")

_KEY = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_MAX = 64 * 1024


class MemoryStore:
    def __init__(self, memory_dir: Path, repos_dir: Path):
        self.memory_dir = Path(memory_dir)
        self.repos_dir = Path(repos_dir)

    def _parts(self, scope: str, key: str | None = None) -> tuple[Path, str]:
        if scope not in {"global", "project", "role"}:
            raise ValueError("invalid memory scope")
        if scope == "global":
            if key is not None:
                raise ValueError("global memory has no key")
            return self.memory_dir, "global.md"
        if key is None or not _KEY.fullmatch(key):
            raise ValueError("invalid memory key")
        subdir = "projects" if scope == "project" else "roles"
        return self.memory_dir / subdir, f"{key}.md"

    def _path(self, scope: str, key: str | None = None) -> Path:
        root_dir, rel_name = self._parts(scope, key)
        return root_dir / rel_name

    def _resolve_read(self, scope: str, key: str | None = None) -> Path | None:
        root_dir, rel_name = self._parts(scope, key)
        return resolve_safe_file(
            root_dir,
            rel_name,
            outer_root=self.memory_dir,
            allowed_suffixes=(".md",),
        )

    def _resolve_write(self, scope: str, key: str | None = None) -> Path:
        root_dir, rel_name = self._parts(scope, key)
        return resolve_safe_write_target(
            root_dir,
            rel_name,
            outer_root=self.memory_dir,
            allowed_suffixes=(".md",),
        )

    def read_repo_agents_md(self, project_id: str) -> str | None:
        if not project_id or not _KEY.fullmatch(str(project_id)):
            raise InvalidFileTargetError("invalid project id")
        repo_dir = self.repos_dir / project_id
        resolved = resolve_safe_file(
            repo_dir,
            "AGENTS.md",
            outer_root=self.repos_dir,
            allowed_names=("AGENTS.md",),
        )
        if resolved is None:
            return None
        try:
            return resolved.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None

    @staticmethod
    def _read(path: Path | None) -> str:
        if path is None:
            return ""
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def list_entries(self, project_ids: Iterable[str], bot_ids: Iterable[str] | None = None) -> dict:
        def entry(scope: str, key: str | None = None) -> dict:
            resolved = self._resolve_read(scope, key)
            content = self._read(resolved)
            try:
                updated = (
                    datetime.fromtimestamp(resolved.stat().st_mtime, timezone.utc).isoformat()
                    if resolved is not None and resolved.exists()
                    else None
                )
            except OSError:
                updated = None
            return {"content": content, "updated_at": updated}

        projects = {}
        for pid in project_ids:
            data = entry("project", pid)
            data["repo_agents_md"] = self.read_repo_agents_md(pid)
            projects[pid] = data
        return {
            "global": entry("global"),
            "projects": projects,
            "roles": {
                role: entry("role", role)
                for role in (bot_ids or ("supervisor", "dev", "audit", "release"))
            },
        }

    def read(self, scope: str, key: str | None = None) -> str:
        return self._read(self._resolve_read(scope, key))

    def write(self, scope: str, key: str | None, content: str) -> None:
        if not isinstance(content, str):
            raise ValueError("content must be text")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX:
            raise ValueError("memory content exceeds 64 KB")
        path = self._resolve_write(scope, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(encoded)
        os.replace(tmp, path)

    def compose_for(self, role: str, project_id: str | None = None) -> str:
        if not _KEY.fullmatch(role):
            raise ValueError("invalid role")
        parts = []
        for title, scope, key in (
            ("全局规范", "global", None),
            ("项目记忆", "project", project_id),
            (f"角色记忆：{role}", "role", role),
        ):
            if key is None and scope == "project":
                continue
            try:
                text = self.read(scope, key).strip()
            except (PathBoundaryError, InvalidFileTargetError) as exc:
                log.warning("Skipping unsafe memory file scope=%s key=%s: %s", scope, key, exc)
                continue
            if text:
                parts.append(f"### {title}\n{text}")
        if not parts:
            return ""
        body = "\n\n".join(parts)
        if len(body) > 5800:
            body = body[:5797].rsplit(" ", 1)[0] + "..."
        return "## 团队长期记忆与规范\n\n" + body
