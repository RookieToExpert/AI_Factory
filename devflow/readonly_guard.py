"""Orchestrator-level read-only guard for git working trees (defense-in-depth)."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Iterable

log = logging.getLogger("devflow.readonly_guard")

GIT_TIMEOUT_SEC = 30
_HASH_CHUNK_BYTES = 65536


@dataclass
class RepoSnapshot:
    repo_root: Path
    head_sha: str | None
    branch_ref: str | None
    status_raw: bytes
    entries: dict[str, tuple[str, str | None]]
    untracked_fingerprints: dict[str, tuple[str, str]]
    existing_untracked_parents: frozenset[Path] = frozenset()


@dataclass
class RepoViolation:
    repo_root: str
    head_before: str | None
    head_after: str | None
    changed_paths: list[str]
    reverted_paths: list[str]
    unrecoverable_paths: list[str]
    fully_reverted: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "repo_root": self.repo_root,
            "head_before": self.head_before,
            "head_after": self.head_after,
            "changed_paths": list(self.changed_paths),
            "reverted_paths": list(self.reverted_paths),
            "unrecoverable_paths": list(self.unrecoverable_paths),
            "fully_reverted": self.fully_reverted,
        }
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass
class ReadOnlyViolation:
    role: str
    cli: str
    model: str
    stage: str
    directories: list[str]
    paths: list[str]
    fully_reverted: bool
    repos: list[RepoViolation]
    unrecoverable_paths: list[str] = field(default_factory=list)

    @property
    def file_count(self) -> int:
        return len(self.paths)

    def to_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "cli": self.cli,
            "model": self.model,
            "stage": self.stage,
            "directories": list(self.directories),
            "paths": list(self.paths),
            "fully_reverted": self.fully_reverted,
            "unrecoverable_paths": list(self.unrecoverable_paths),
            "repos": [r.to_dict() for r in self.repos],
        }

    def format_warning(self, role_label: str | None = None) -> str:
        label = role_label or self.role
        count = self.file_count
        if count == 0 and any(r.head_before != r.head_after for r in self.repos):
            base = f"⚠️ {label} 在只读阶段变更了 Git HEAD，已回滚"
        else:
            base = f"⚠️ {label} 在只读阶段修改了 {count} 个文件，已回滚"
        if not self.fully_reverted:
            if self.unrecoverable_paths:
                sample = ", ".join(self.unrecoverable_paths[:5])
                suffix = f" 等 {len(self.unrecoverable_paths)} 项" if len(self.unrecoverable_paths) > 5 else ""
                base += f"（运行前已存在的未跟踪文件被改动，无法恢复：{sample}{suffix}）"
            else:
                base += "（部分变更未能完全回滚，请人工核查）"
        return base


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = GIT_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        timeout=timeout,
    )


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _safe_target_in_repo(repo_root: Path, rel_path: str) -> Path | None:
    """Resolve rel_path strictly inside repo_root without following final symlink."""
    if not rel_path or os.path.isabs(rel_path):
        return None
    norm = os.path.normpath(rel_path)
    if norm in ("", ".") or norm == ".." or norm.startswith(f"..{os.sep}"):
        return None
    root = repo_root.resolve()
    parts = Path(norm).parts
    if any(part in ("", ".", "..") for part in parts):
        return None
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            try:
                resolved_parent = cur.resolve()
            except OSError:
                return None
            if not _is_within(resolved_parent, root):
                return None
    candidate = cur / parts[-1]
    try:
        parent_resolved = candidate.parent.resolve()
    except OSError:
        return None
    if not _is_within(parent_resolved, root):
        return None
    return candidate


def _parse_porcelain_z(raw: bytes) -> dict[str, tuple[str, str | None]]:
    """Parse `git status --porcelain=v1 -uall -z` output into {path: (xy, orig_path)}."""
    entries: dict[str, tuple[str, str | None]] = {}
    if not raw:
        return entries
    tokens = raw.split(b"\0")
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 4 or tok[2:3] != b" ":
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = os.fsdecode(tok[3:])
        orig_path: str | None = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < n:
                orig_path = os.fsdecode(tokens[i])
                i += 1
        entries[path] = (xy, orig_path)
    return entries


def _fingerprint_path(repo_root: Path, rel_path: str) -> tuple[str, str]:
    target = _safe_target_in_repo(repo_root, rel_path)
    if target is None:
        return ("invalid", "")
    try:
        if target.is_symlink():
            return ("symlink", os.readlink(target))
        if not target.exists():
            return ("missing", "")
        if target.is_dir():
            return ("dir", "")
        h = hashlib.sha256()
        with target.open("rb") as fp:
            while True:
                chunk = fp.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                h.update(chunk)
        return ("file", h.hexdigest())
    except OSError:
        return ("error", "")


def _collect_parent_dirs(repo_root: Path, rel_paths: Iterable[str]) -> frozenset[Path]:
    root = repo_root.resolve()
    parents: set[Path] = set()
    for rel in rel_paths:
        target = _safe_target_in_repo(root, rel)
        if target is None:
            continue
        cur = target.parent
        while cur != root and _is_within(cur, root):
            parents.add(cur)
            cur = cur.parent
    return frozenset(parents)


def discover_git_roots(
    paths: Iterable[Path | None],
    *,
    skip_dirs: Iterable[Path | None] = (),
    env: dict[str, str] | None = None,
) -> list[Path]:
    """Return deduplicated git working-tree roots for the given candidate directories."""
    skip_roots: list[Path] = []
    for sd in skip_dirs:
        if sd is None:
            continue
        try:
            skip_roots.append(Path(sd).resolve())
        except OSError:
            continue

    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in paths:
        if candidate is None:
            continue
        try:
            cand_path = Path(candidate)
            if not cand_path.is_dir():
                continue
            resolved = cand_path.resolve()
            if any(_is_within(resolved, sr) for sr in skip_roots):
                continue
            proc = _run_git(
                ["rev-parse", "--is-inside-work-tree", "--show-toplevel"],
                cwd=resolved,
                env=env,
            )
            if proc.returncode != 0:
                continue
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            if len(lines) < 2 or lines[0] != b"true":
                continue
            top = Path(os.fsdecode(lines[1])).resolve()
            if any(_is_within(top, sr) for sr in skip_roots):
                continue
            if top not in seen:
                seen.add(top)
                roots.append(top)
        except Exception:
            log.warning("ReadOnlyGuard failed to inspect candidate dir %s", candidate, exc_info=True)
    return roots


def _capture_repo(repo_root: Path, *, env: dict[str, str] | None = None) -> RepoSnapshot:
    head_proc = _run_git(["rev-parse", "--verify", "HEAD"], cwd=repo_root, env=env)
    head_sha = head_proc.stdout.decode("ascii", errors="replace").strip() if head_proc.returncode == 0 else None

    branch_proc = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=repo_root, env=env)
    branch_ref = branch_proc.stdout.decode("utf-8", errors="replace").strip() if branch_proc.returncode == 0 else None

    status_proc = _run_git(["status", "--porcelain=v1", "-uall", "-z"], cwd=repo_root, env=env)
    if status_proc.returncode != 0:
        err = status_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git status failed in {repo_root}: {err}")
    status_raw = status_proc.stdout
    entries = _parse_porcelain_z(status_raw)
    untracked_paths = [p for p, (xy, _) in entries.items() if xy == "??"]
    fingerprints = {p: _fingerprint_path(repo_root, p) for p in untracked_paths}
    return RepoSnapshot(
        repo_root=repo_root,
        head_sha=head_sha,
        branch_ref=branch_ref,
        status_raw=status_raw,
        entries=entries,
        untracked_fingerprints=fingerprints,
        existing_untracked_parents=_collect_parent_dirs(repo_root, untracked_paths),
    )


def _diff_name_only(
    repo_root: Path,
    head_before: str | None,
    head_after: str | None,
    *,
    env: dict[str, str] | None = None,
) -> list[str]:
    if not head_before or not head_after or head_before == head_after:
        return []
    proc = _run_git(["diff", "--name-only", "-z", head_before, head_after], cwd=repo_root, env=env)
    if proc.returncode != 0:
        log.warning(
            "ReadOnlyGuard git diff failed in %s (%s..%s): %s",
            repo_root,
            head_before,
            head_after,
            proc.stderr.decode("utf-8", errors="replace").strip(),
        )
        return []
    return [os.fsdecode(tok) for tok in proc.stdout.split(b"\0") if tok]


def _remove_new_untracked(
    repo_root: Path,
    rel_paths: Iterable[str],
    *,
    protected_parents: frozenset[Path],
) -> list[str]:
    """Delete newly created untracked files/dirs strictly under repo_root. Returns error messages."""
    errors: list[str] = []
    root = repo_root.resolve()
    removed_parents: list[Path] = []
    for rel in rel_paths:
        target = _safe_target_in_repo(root, rel)
        if target is None:
            errors.append(f"unsafe path rejected: {rel}")
            continue
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            elif not target.exists():
                continue
            else:
                target.unlink()
            removed_parents.append(target.parent)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")

    # Prune empty directories created solely for the newly removed untracked paths
    for parent in sorted(set(removed_parents), key=lambda p: len(p.parts), reverse=True):
        cur = parent
        while cur != root and _is_within(cur, root):
            if cur in protected_parents:
                break
            try:
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent
    return errors


class ReadOnlyGuard:
    """Captures git snapshots before a read-only run and reverts any mutation afterward."""

    def __init__(self, snapshots: list[RepoSnapshot], *, env: dict[str, str] | None = None) -> None:
        self._snapshots = snapshots
        self._env = env

    @property
    def watched_roots(self) -> list[Path]:
        return [s.repo_root for s in self._snapshots]

    @classmethod
    def capture(
        cls,
        paths: Iterable[Path | None],
        *,
        skip_dirs: Iterable[Path | None] = (),
        env: dict[str, str] | None = None,
    ) -> "ReadOnlyGuard":
        snapshots: list[RepoSnapshot] = []
        try:
            roots = discover_git_roots(paths, skip_dirs=skip_dirs, env=env)
            for root in roots:
                try:
                    snapshots.append(_capture_repo(root, env=env))
                except Exception:
                    log.exception("ReadOnlyGuard failed to capture snapshot for %s", root)
        except Exception:
            log.exception("ReadOnlyGuard.capture failed unexpectedly")
        return cls(snapshots, env=env)

    def _verify_and_revert_repo(self, before: RepoSnapshot) -> RepoViolation | None:
        repo_root = before.repo_root
        after = _capture_repo(repo_root, env=self._env)

        head_changed = after.head_sha != before.head_sha
        branch_changed = after.branch_ref != before.branch_ref
        status_changed = after.status_raw != before.status_raw

        modified_existing_untracked: list[str] = []
        for rel_path, before_fp in before.untracked_fingerprints.items():
            after_fp = _fingerprint_path(repo_root, rel_path)
            if after_fp != before_fp:
                modified_existing_untracked.append(rel_path)

        if not (head_changed or branch_changed or status_changed or modified_existing_untracked):
            return None

        changed_set: list[str] = []
        seen_changed: set[str] = set()

        def _add_changed(p: str | None) -> None:
            if p and p not in seen_changed:
                seen_changed.add(p)
                changed_set.append(p)

        all_status_keys = list(before.entries.keys()) + [k for k in after.entries.keys() if k not in before.entries]
        for key in all_status_keys:
            b_val = before.entries.get(key)
            a_val = after.entries.get(key)
            if b_val != a_val:
                _add_changed(key)
                if b_val and b_val[1]:
                    _add_changed(b_val[1])
                if a_val and a_val[1]:
                    _add_changed(a_val[1])

        for p in _diff_name_only(repo_root, before.head_sha, after.head_sha, env=self._env):
            _add_changed(p)

        for p in modified_existing_untracked:
            _add_changed(p)

        revert_errors: list[str] = []
        unrecoverable = list(modified_existing_untracked)

        # 1. Restore branch & HEAD via git reset --hard <head_before>
        if before.head_sha:
            if branch_changed:
                if before.branch_ref and before.branch_ref.startswith("refs/heads/"):
                    short_branch = before.branch_ref[len("refs/heads/") :]
                    co = _run_git(
                        ["checkout", "-f", "-B", short_branch, before.head_sha],
                        cwd=repo_root,
                        env=self._env,
                    )
                else:
                    co = _run_git(
                        ["checkout", "--detach", "-f", before.head_sha],
                        cwd=repo_root,
                        env=self._env,
                    )
                if co.returncode != 0:
                    revert_errors.append(
                        f"git checkout failed: {co.stderr.decode('utf-8', errors='replace').strip()}"
                    )
            reset_proc = _run_git(["reset", "--hard", before.head_sha], cwd=repo_root, env=self._env)
            if reset_proc.returncode != 0:
                revert_errors.append(
                    f"git reset --hard failed: {reset_proc.stderr.decode('utf-8', errors='replace').strip()}"
                )
        else:
            if after.head_sha:
                if before.branch_ref:
                    _run_git(["symbolic-ref", "HEAD", before.branch_ref], cwd=repo_root, env=self._env)
                _run_git(["update-ref", "-d", "HEAD"], cwd=repo_root, env=self._env)
                _run_git(["read-tree", "--empty"], cwd=repo_root, env=self._env)

        # 2. Delete ONLY newly created untracked files remaining after reset
        #    (never `git clean`, so pre-existing untracked files survive; query status
        #    post-reset so tracked files restored by `reset --hard` are never unlinked).
        before_untracked = set(before.untracked_fingerprints.keys())
        post_reset_status = _run_git(["status", "--porcelain=v1", "-uall", "-z"], cwd=repo_root, env=self._env)
        if post_reset_status.returncode == 0:
            post_reset_entries = _parse_porcelain_z(post_reset_status.stdout)
            post_reset_untracked = {p for p, (xy, _) in post_reset_entries.items() if xy == "??"}
            new_untracked = sorted(post_reset_untracked - before_untracked)
        else:
            revert_errors.append(
                f"post-reset git status failed: {post_reset_status.stderr.decode('utf-8', errors='replace').strip()}"
            )
            after_untracked = {p for p, (xy, _) in after.entries.items() if xy == "??"}
            new_untracked = sorted(after_untracked - before_untracked)
        if new_untracked:
            revert_errors.extend(
                _remove_new_untracked(
                    repo_root,
                    new_untracked,
                    protected_parents=before.existing_untracked_parents,
                )
            )

        # 3. Verify final repository state
        final_head_ok = False
        final_branch_ok = False
        final_status_ok = False
        try:
            final_snap = _capture_repo(repo_root, env=self._env)
            final_head_ok = final_snap.head_sha == before.head_sha
            final_branch_ok = (before.branch_ref is None) or (final_snap.branch_ref == before.branch_ref)
            final_status_ok = final_snap.status_raw == before.status_raw
        except Exception as exc:
            revert_errors.append(f"post-revert verify failed: {exc}")

        fully_reverted = (
            (not revert_errors)
            and (not unrecoverable)
            and final_head_ok
            and final_branch_ok
            and final_status_ok
        )
        unrecoverable_set = set(unrecoverable)
        reverted_paths = [p for p in changed_set if p not in unrecoverable_set] if not revert_errors else []
        return RepoViolation(
            repo_root=str(repo_root),
            head_before=before.head_sha,
            head_after=after.head_sha,
            changed_paths=changed_set,
            reverted_paths=reverted_paths,
            unrecoverable_paths=unrecoverable,
            fully_reverted=fully_reverted,
            error="; ".join(revert_errors) if revert_errors else None,
        )

    def verify_and_revert(
        self,
        *,
        role: str,
        cli: str,
        model: str,
        stage: str,
    ) -> ReadOnlyViolation | None:
        if not self._snapshots:
            return None
        repo_violations: list[RepoViolation] = []
        for snap in self._snapshots:
            try:
                rv = self._verify_and_revert_repo(snap)
                if rv is not None:
                    repo_violations.append(rv)
            except Exception:
                log.exception("ReadOnlyGuard failed to verify/revert %s", snap.repo_root)
        if not repo_violations:
            return None

        multi_repo = len(repo_violations) > 1
        combined_paths: list[str] = []
        combined_unrecoverable: list[str] = []
        for rv in repo_violations:
            prefix = f"{Path(rv.repo_root).name}/" if multi_repo else ""
            for p in rv.changed_paths:
                combined_paths.append(f"{prefix}{p}")
            for p in rv.unrecoverable_paths:
                combined_unrecoverable.append(f"{prefix}{p}")

        return ReadOnlyViolation(
            role=role,
            cli=cli,
            model=model,
            stage=stage,
            directories=[rv.repo_root for rv in repo_violations],
            paths=combined_paths,
            fully_reverted=all(rv.fully_reverted for rv in repo_violations),
            repos=repo_violations,
            unrecoverable_paths=combined_unrecoverable,
        )
