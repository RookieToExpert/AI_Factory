"""Human-editable three-layer Markdown memory store."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import Iterable

_KEY = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_MAX = 64 * 1024


class MemoryStore:
    def __init__(self, memory_dir: Path, repos_dir: Path):
        self.memory_dir = Path(memory_dir)
        self.repos_dir = Path(repos_dir)

    def _path(self, scope: str, key: str | None = None) -> Path:
        if scope not in {"global", "project", "role"}:
            raise ValueError("invalid memory scope")
        if scope == "global":
            if key is not None:
                raise ValueError("global memory has no key")
            return self.memory_dir / "global.md"
        if key is None or not _KEY.fullmatch(key):
            raise ValueError("invalid memory key")
        return self.memory_dir / ("projects" if scope == "project" else "roles") / f"{key}.md"

    @staticmethod
    def _read(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def list_entries(self, project_ids: Iterable[str], bot_ids: Iterable[str] | None = None) -> dict:
        def entry(path: Path) -> dict:
            content = self._read(path)
            try:
                updated = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat() if path.exists() else None
            except OSError:
                updated = None
            return {"content": content, "updated_at": updated}

        projects = {}
        for pid in project_ids:
            data = entry(self._path("project", pid))
            agents = self.repos_dir / pid / "AGENTS.md"
            data["repo_agents_md"] = self._read(agents) if agents.is_file() else None
            projects[pid] = data
        return {
            "global": entry(self._path("global")),
            "projects": projects,
            "roles": {role: entry(self._path("role", role)) for role in (bot_ids or ("supervisor", "dev", "audit", "release"))},
        }

    def read(self, scope: str, key: str | None = None) -> str:
        return self._read(self._path(scope, key))

    def write(self, scope: str, key: str | None, content: str) -> None:
        if not isinstance(content, str):
            raise ValueError("content must be text")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX:
            raise ValueError("memory content exceeds 64 KB")
        path = self._path(scope, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(encoded)
        os.replace(tmp, path)

    def compose_for(self, role: str, project_id: str | None = None) -> str:
        if not _KEY.fullmatch(role):
            raise ValueError("invalid role")
        parts = []
        for title, scope, key in (("全局规范", "global", None), ("项目记忆", "project", project_id), (f"角色记忆：{role}", "role", role)):
            if key is None and scope == "project":
                continue
            text = self.read(scope, key).strip()
            if text:
                parts.append(f"### {title}\n{text}")
        if not parts:
            return ""
        body = "\n\n".join(parts)
        if len(body) > 5800:
            body = body[:5797].rsplit(" ", 1)[0] + "..."
        return "## 团队长期记忆与规范\n\n" + body
