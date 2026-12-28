"""Git mirror, isolated worktree, independent test runner, and GitHub PR operations."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env

log = logging.getLogger("devflow.git_ops")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


class MergeShaUnverifiedError(RuntimeError):
    """Raised when a merged PR's exact merge commit SHA cannot be verified in GitHub or local mirror."""


class MergeConflictError(RuntimeError):
    """Raised when syncing a worktree with origin/<default_branch> hits a merge/rebase conflict."""


@dataclass
class TestReport:
    __test__ = False
    passed: bool
    summary: str
    output: str
    exit_code: int | None = None
    commands: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class DiffStats:
    files: tuple[str, ...]
    file_count: int
    lines_added: int
    lines_deleted: int
    file_stats: tuple[tuple[str, int, int], ...] = ()

    @property
    def total_lines(self) -> int:
        return self.lines_added + self.lines_deleted


def _run(
    argv: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    timeout: int = 300,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"命令失败 ({' '.join(argv[:4])}): {err[-600:]}")
    return proc


def _git_auth_args() -> list[str]:
    return [
        "git",
        "-c", "core.hooksPath=/dev/null",
        "-c", "credential.https://github.com.helper=",
        "-c", "credential.https://github.com.helper=!/opt/homebrew/bin/gh auth git-credential",
    ]


def ensure_clean_mirror(cfg: AppConfig, project: ProjectConfig) -> Path:
    """Ensure ~/dev/devflow/repos/<project> exists and is freshly synced with origin/<default_branch>."""
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    remote_url = f"https://github.com/{project.repository}.git"
    if not (repo_dir / ".git").exists():
        cfg.repos_dir.mkdir(parents=True, exist_ok=True)
        _run([*_git_auth_args(), "clone", remote_url, str(repo_dir)], cwd=cfg.repos_dir, env=env, timeout=180)
    else:
        _run([*_git_auth_args(), "remote", "set-url", "origin", remote_url], cwd=repo_dir, env=env, timeout=30)
        _run([*_git_auth_args(), "fetch", "origin", project.default_branch, "--prune"], cwd=repo_dir, env=env, timeout=120)
        _run(
            [*_git_auth_args(), "checkout", "-B", project.default_branch, f"origin/{project.default_branch}"],
            cwd=repo_dir,
            env=env,
            timeout=60,
        )
        _run([*_git_auth_args(), "clean", "-fd"], cwd=repo_dir, env=env, timeout=60)
    return repo_dir


def create_worktree(cfg: AppConfig, project: ProjectConfig, task_id: str, slug: str) -> tuple[Path, str, str]:
    """Create an isolated worktree + feature branch from fresh origin/<default_branch>."""
    env = build_subprocess_env(cfg)
    repo_dir = ensure_clean_mirror(cfg, project)
    base_sha = _run(["git", "rev-parse", f"origin/{project.default_branch}"], cwd=repo_dir, env=env).stdout.strip()

    safe_slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:32] or "task"
    branch = f"devflow/{task_id.lower()}-{safe_slug}"
    wt_path = cfg.worktrees_dir / f"{task_id}-{project.id}"
    cfg.worktrees_dir.mkdir(parents=True, exist_ok=True)

    if wt_path.exists():
        _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_dir, env=env, check=False)
        shutil.rmtree(wt_path, ignore_errors=True)
    _run(["git", "worktree", "prune"], cwd=repo_dir, env=env, check=False)
    _run(["git", "branch", "-D", branch], cwd=repo_dir, env=env, check=False)
    _run(
        ["git", "worktree", "add", "-b", branch, str(wt_path), base_sha],
        cwd=repo_dir,
        env=env,
        timeout=60,
    )
    try:
        bootstrap_worktree(cfg, project, wt_path)
    except Exception:
        remove_worktree(cfg, project, wt_path)
        raise
    return wt_path, branch, base_sha


def bootstrap_worktree(cfg: AppConfig, project: ProjectConfig, wt_path: Path) -> list[str]:
    """Initialize a newly-created worktree from declarative project settings."""
    root = wt_path.resolve()
    logs: list[str] = []
    env = build_subprocess_env(cfg)
    exclude_targets: list[str] = []
    for link in project.shared_links:
        source = str(link.get("source", ""))
        target = str(link.get("target", ""))
        target_path = Path(target)
        if not target.strip() or target_path.is_absolute():
            raise ValueError(f"shared link target must be a non-empty relative path: {target!r}")
        destination = root / target_path
        resolved_destination = destination.resolve()
        try:
            relative_target = resolved_destination.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"shared link target escapes worktree: {target!r}") from exc
        if resolved_destination == root:
            raise ValueError(f"shared link target must be inside worktree: {target!r}")
        normalized_target = relative_target.as_posix()
        src = Path(source).expanduser().resolve()
        if not src.exists():
            logs.append(f"⏭ 跳过共享软链 {normalized_target}（源不存在: {src}）")
            continue
        if destination.exists() or destination.is_symlink():
            logs.append(f"⏭ 跳过共享软链 {normalized_target}（目标已存在）")
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(src)
        exclude_targets.append(normalized_target)
        logs.append(f"🔗 创建共享软链 {normalized_target} -> {src}")

    if exclude_targets and (root / ".git").exists():
        try:
            exclude_path = Path(_run(
                ["git", "rev-parse", "--git-path", "info/exclude"],
                cwd=root,
                env=env,
                timeout=30,
            ).stdout.strip())
            if not exclude_path.is_absolute():
                exclude_path = (root / exclude_path).resolve()
            existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
            existing_targets = {line.strip().lstrip("/") for line in existing.splitlines() if line.strip() and not line.lstrip().startswith("#")}
            additions = [target for target in exclude_targets if target not in existing_targets]
            if additions:
                exclude_path.parent.mkdir(parents=True, exist_ok=True)
                with exclude_path.open("a", encoding="utf-8") as fh:
                    for target in additions:
                        fh.write(f"{target}\n")
                logs.append(f"📝 已写入 Git info/exclude: {', '.join(additions)}")
        except Exception as exc:
            logs.append(f"⚠️ 写入 Git info/exclude 失败: {exc}")

    for cmd in project.setup_commands:
        cmd_list = [str(part) for part in cmd]
        _run(cmd_list, cwd=root, env=env, timeout=300, check=True)
        logs.append(f"✅ 初始化命令完成: {' '.join(cmd_list)}")
    return logs


def verify_project_baseline(cfg: AppConfig, project: ProjectConfig) -> TestReport:
    """Run bootstrap and configured tests in a disposable detached worktree."""
    repo_dir = ensure_clean_mirror(cfg, project)
    env = build_subprocess_env(cfg)
    base_sha = _run(["git", "rev-parse", f"origin/{project.default_branch}"], cwd=repo_dir, env=env).stdout.strip()
    cfg.worktrees_dir.mkdir(parents=True, exist_ok=True)
    safe_project_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", project.id).strip("-") or "project"
    wt_path = cfg.worktrees_dir / f"_preflight-{safe_project_id}-{uuid.uuid4().hex[:8]}"
    try:
        _run(["git", "worktree", "add", "--detach", str(wt_path), base_sha], cwd=repo_dir, env=env, timeout=60)
        try:
            bootstrap_worktree(cfg, project, wt_path)
        except Exception as exc:
            return TestReport(passed=False, summary=f"❌ 工作区初始化失败: {exc}", output=str(exc))
        return run_project_tests(cfg, project, wt_path)
    finally:
        remove_worktree(cfg, project, wt_path)


def remove_worktree(cfg: AppConfig, project: ProjectConfig, wt_path: Path | None) -> None:
    if not wt_path:
        return
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    git_cwd = repo_dir
    if not ((repo_dir / ".git").exists() or (repo_dir / "HEAD").exists()) and wt_path.exists():
        common_dir = _run(["git", "rev-parse", "--git-common-dir"], cwd=wt_path, env=env, check=False).stdout.strip()
        if common_dir:
            common_path = Path(common_dir)
            if not common_path.is_absolute():
                common_path = (wt_path / common_path).resolve()
            git_cwd = common_path.parent if common_path.name == ".git" else common_path
    if git_cwd != repo_dir or (repo_dir / ".git").exists() or (repo_dir / "HEAD").exists():
        _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=git_cwd, env=env, check=False)
        _run(["git", "worktree", "prune"], cwd=git_cwd, env=env, check=False)
    shutil.rmtree(wt_path, ignore_errors=True)


def prune_worktrees(cfg: AppConfig, project: ProjectConfig) -> None:
    """Prune stale worktree administrative metadata in a project's mirror repository."""
    repo_dir = cfg.repos_dir / project.id
    if (repo_dir / ".git").exists() or (repo_dir / "HEAD").exists():
        _run(["git", "worktree", "prune"], cwd=repo_dir, env=build_subprocess_env(cfg), timeout=30, check=False)


def resolve_merge_base(
    cfg: AppConfig,
    wt_path: Path | None,
    base_sha: str | None = None,
    head_sha: str = "HEAD",
    *,
    default_branch: str | None = None,
) -> str | None:
    """Resolve the effective merge-base for computing this task's net diff against the target branch."""
    if not wt_path or not (wt_path / ".git").exists():
        return base_sha
    env = build_subprocess_env(cfg)

    def _ref_exists(ref: str) -> bool:
        proc = _run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=wt_path,
            env=env,
            timeout=30,
            check=False,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _merge_base(ref_a: str, ref_b: str) -> str | None:
        proc = _run(
            ["git", "merge-base", ref_a, ref_b],
            cwd=wt_path,
            env=env,
            timeout=30,
            check=False,
        )
        out = proc.stdout.strip()
        return out if proc.returncode == 0 and out else None

    if default_branch:
        origin_ref = f"refs/remotes/origin/{default_branch}"
        if _ref_exists(origin_ref):
            mb = _merge_base(origin_ref, head_sha)
            if mb:
                return mb
    else:
        for origin_ref in (
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
            "refs/remotes/origin/master",
        ):
            if not _ref_exists(origin_ref):
                continue
            if base_sha:
                anc = _run(
                    ["git", "merge-base", "--is-ancestor", base_sha, origin_ref],
                    cwd=wt_path,
                    env=env,
                    timeout=30,
                    check=False,
                )
                if anc.returncode != 0:
                    continue
            mb = _merge_base(origin_ref, head_sha)
            if mb:
                return mb

    if base_sha:
        mb = _merge_base(base_sha, head_sha)
        if mb:
            return mb
        return base_sha
    return None


def get_merge_conflict_diff(cfg: AppConfig, wt_path: Path | None, head_sha: str | None) -> str:
    """Return combined conflict-resolution hunks (`git show --cc`) for a merge commit, or empty string."""
    if not wt_path or not (wt_path / ".git").exists() or not head_sha:
        return ""
    try:
        proc = _run(
            ["git", "show", "--cc", "--format=", head_sha],
            cwd=wt_path,
            env=build_subprocess_env(cfg),
            timeout=60,
            check=False,
        )
    except Exception:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def commit_worktree_changes(
    cfg: AppConfig,
    wt_path: Path,
    base_sha: str,
    commit_message: str,
    *,
    default_branch: str | None = None,
) -> tuple[str, str, str]:
    """Stage all changes, commit if dirty, and return (head_sha, diff_text, diff_hash) using 3-dot merge-base net diff."""
    env = build_subprocess_env(cfg)
    _run(["git", "add", "-A"], cwd=wt_path, env=env, timeout=30)
    status = _run(["git", "status", "--porcelain"], cwd=wt_path, env=env, timeout=30).stdout.strip()
    if status:
        _run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-m", commit_message],
            cwd=wt_path,
            env=env,
            timeout=60,
        )
    head_sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, env=env, timeout=30).stdout.strip()
    effective_base = resolve_merge_base(
        cfg, wt_path, base_sha, head_sha, default_branch=default_branch
    ) or base_sha
    diff_text = _run(["git", "diff", f"{effective_base}..{head_sha}"], cwd=wt_path, env=env, timeout=60).stdout
    diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest() if diff_text.strip() else ""
    return head_sha, diff_text, diff_hash


def get_diff_between(cfg: AppConfig, wt_path: Path, from_sha: str | None, to_sha: str | None) -> str:
    """Return the committed diff between two revisions, or an empty string on failure."""
    if not from_sha or not to_sha or from_sha == to_sha:
        return ""
    try:
        proc = _run(
            ["git", "diff", f"{from_sha}..{to_sha}"],
            cwd=wt_path,
            env=build_subprocess_env(cfg),
            timeout=60,
            check=False,
        )
    except Exception:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _normalize_numstat_path(raw_path: str) -> str:
    """Normalize git diff --numstat path (handling rename syntax like `dir/{a => b}` or `a => b`)."""
    text = raw_path.strip()
    if " => " not in text:
        return text
    brace_match = re.match(r"^(.*)\{[^}]* => ([^}]*)\}(.*)$", text)
    if brace_match:
        prefix, new_part, suffix = brace_match.groups()
        return re.sub(r"//+", "/", f"{prefix}{new_part}{suffix}").lstrip("/")
    return text.rsplit(" => ", 1)[-1].strip()


def parse_diff_text_stats(diff_text: str) -> DiffStats:
    """Fallback diff statistics parser from unified diff text when git numstat is unavailable."""
    if not diff_text:
        return DiffStats(files=(), file_count=0, lines_added=0, lines_deleted=0, file_stats=())
    files: list[str] = []
    per_file: dict[str, list[int]] = {}
    current_file: str | None = None
    added = 0
    deleted = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            path = m.group(2) if m else line.removeprefix("diff --git ").strip()
            current_file = path or None
            if current_file and current_file not in per_file:
                per_file[current_file] = [0, 0]
                files.append(current_file)
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
            if current_file and current_file in per_file:
                per_file[current_file][0] += 1
        elif line.startswith("-") and not line.startswith("---"):
            deleted += 1
            if current_file and current_file in per_file:
                per_file[current_file][1] += 1
    file_stats = tuple((f, per_file[f][0], per_file[f][1]) for f in files)
    return DiffStats(
        files=tuple(files),
        file_count=len(files),
        lines_added=added,
        lines_deleted=deleted,
        file_stats=file_stats,
    )


def get_diff_numstat(
    cfg: AppConfig,
    wt_path: Path | None,
    base_sha: str | None,
    head_sha: str | None,
    *,
    fallback_diff_text: str = "",
    default_branch: str | None = None,
) -> DiffStats:
    """Compute changed files and added/deleted lines via `git diff --numstat <merge-base>..head_sha`."""
    if wt_path and (wt_path / ".git").exists() and head_sha:
        try:
            effective_base = resolve_merge_base(
                cfg, wt_path, base_sha, head_sha, default_branch=default_branch
            )
            if effective_base:
                if effective_base == head_sha:
                    return DiffStats(files=(), file_count=0, lines_added=0, lines_deleted=0, file_stats=())
                proc = _run(
                    ["git", "diff", "--numstat", f"{effective_base}..{head_sha}"],
                    cwd=wt_path,
                    env=build_subprocess_env(cfg),
                    timeout=60,
                    check=False,
                )
                if proc.returncode == 0:
                    files: list[str] = []
                    file_stats_list: list[tuple[str, int, int]] = []
                    added_total = 0
                    deleted_total = 0
                    for raw_line in proc.stdout.splitlines():
                        if not raw_line.strip():
                            continue
                        parts = raw_line.split("\t", 2)
                        if len(parts) != 3:
                            continue
                        add_s, del_s, path_s = parts
                        norm_path = _normalize_numstat_path(path_s)
                        add_n = int(add_s) if add_s.isdigit() else 0
                        del_n = int(del_s) if del_s.isdigit() else 0
                        added_total += add_n
                        deleted_total += del_n
                        if norm_path:
                            files.append(norm_path)
                            file_stats_list.append((norm_path, add_n, del_n))
                    return DiffStats(
                        files=tuple(files),
                        file_count=len(files),
                        lines_added=added_total,
                        lines_deleted=deleted_total,
                        file_stats=tuple(file_stats_list),
                    )
        except Exception:
            pass
    return parse_diff_text_stats(fallback_diff_text)


def _resolve_test_command(cmd: tuple[str, ...], wt_path: Path, env: dict[str, str]) -> list[str]:
    """Resolve bare `pytest` cleanly into local/runtime virtualenvs when not globally on PATH."""
    import sys

    argv = list(cmd)
    if not argv or argv[0] != "pytest":
        return argv
    if shutil.which("pytest", path=env.get("PATH", "")):
        return argv
    for rel in (".venv/bin/pytest", ".local/venv/bin/pytest", "venv/bin/pytest"):
        candidate = wt_path / rel
        if candidate.is_file():
            return [str(candidate), *argv[1:]]
    runtime_pytest = Path(sys.executable).parent / "pytest"
    if runtime_pytest.is_file():
        return [str(runtime_pytest), *argv[1:]]
    return argv


def run_project_tests(cfg: AppConfig, project: ProjectConfig, wt_path: Path) -> TestReport:
    """Independently run all configured test commands (never trust model self-reports)."""
    if not project.test_commands:
        return TestReport(passed=True, summary="未配置测试命令（跳过）", output="", exit_code=0, commands=[])

    env = build_subprocess_env(cfg)
    outputs: list[str] = []
    all_passed = True
    results_brief: list[str] = []
    commands_detail: list[dict[str, Any]] = []
    last_exit_code: int | None = 0

    for cmd in project.test_commands:
        resolved = _resolve_test_command(cmd, wt_path, env)
        cmd_str = " ".join(cmd)
        try:
            proc = _run(resolved, cwd=wt_path, env=env, timeout=300, check=False)
            ok = proc.returncode == 0
            last_exit_code = proc.returncode
            commands_detail.append({
                "command": cmd_str,
                "exit_code": proc.returncode,
                "passed": ok,
            })
            results_brief.append(f"{'✅' if ok else '❌'} `{cmd_str}` (rc={proc.returncode})")
            outputs.append(f"$ {cmd_str}\n[exit={proc.returncode}]\n{proc.stdout}\n{proc.stderr}")
            if not ok:
                all_passed = False
                break
        except Exception as exc:
            all_passed = False
            last_exit_code = None
            commands_detail.append({
                "command": cmd_str,
                "exit_code": None,
                "passed": False,
                "error": str(exc),
            })
            results_brief.append(f"❌ `{cmd_str}` ({exc})")
            outputs.append(f"$ {cmd_str}\n[EXCEPTION] {exc}")
            break

    return TestReport(
        passed=all_passed,
        summary="; ".join(results_brief),
        output="\n\n".join(outputs),
        exit_code=last_exit_code,
        commands=commands_detail,
    )


def _push_branch_force_with_lease(wt_path: Path, branch: str, env: dict[str, str]) -> None:
    """Force-with-lease push using live remote ref state so deleted remote branches never fail with stale info."""
    ref = f"refs/heads/{branch}"
    ls_out = _run(
        [*_git_auth_args(), "ls-remote", "--heads", "origin", ref],
        cwd=wt_path,
        env=env,
        timeout=60,
    ).stdout.strip()
    remote_sha = ls_out.splitlines()[0].split()[0] if ls_out else ""
    if not remote_sha:
        # Clean up any stale local remote-tracking ref left over from a previously merged/deleted PR branch
        _run(
            ["git", "update-ref", "-d", f"refs/remotes/origin/{branch}"],
            cwd=wt_path,
            env=env,
            timeout=30,
            check=False,
        )
    lease_arg = f"--force-with-lease={ref}:{remote_sha}"
    _run(
        [*_git_auth_args(), "push", lease_arg, "origin", f"HEAD:{ref}"],
        cwd=wt_path,
        env=env,
        timeout=120,
    )


def push_and_upsert_pr(
    cfg: AppConfig,
    project: ProjectConfig,
    wt_path: Path,
    branch: str,
    title: str,
    body: str,
) -> tuple[int, str]:
    """Push branch and create (or reuse existing) GitHub PR."""
    env = build_subprocess_env(cfg)
    _push_branch_force_with_lease(wt_path, branch, env)

    existing_raw = _run(
        [
            "gh", "pr", "list",
            "--repo", project.repository,
            "--head", branch,
            "--base", project.default_branch,
            "--state", "open",
            "--json", "number,url",
        ],
        cwd=wt_path,
        env=env,
        timeout=60,
    ).stdout
    existing = json.loads(existing_raw or "[]")
    if existing:
        return int(existing[0]["number"]), str(existing[0]["url"])

    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as tmp:
        tmp.write(body)
        body_file = tmp.name
    try:
        pr_url = _run(
            [
                "gh", "pr", "create",
                "--repo", project.repository,
                "--head", branch,
                "--base", project.default_branch,
                "--title", title[:100],
                "--body-file", body_file,
            ],
            cwd=wt_path,
            env=env,
            timeout=60,
        ).stdout.strip()
    finally:
        Path(body_file).unlink(missing_ok=True)

    pr_info = json.loads(
        _run(
            ["gh", "pr", "view", pr_url, "--repo", project.repository, "--json", "number,url"],
            cwd=wt_path,
            env=env,
            timeout=60,
        ).stdout
    )
    return int(pr_info["number"]), str(pr_info["url"])


def push_worktree_branch(cfg: AppConfig, wt_path: Path | None, branch: str) -> bool:
    """Push current worktree HEAD to origin/<branch> safely; no-op for non-git mock directories."""
    if not wt_path or not branch or not (wt_path / ".git").exists():
        return False
    env = build_subprocess_env(cfg)
    _push_branch_force_with_lease(wt_path, branch, env)
    return True


def reset_worktree_head(cfg: AppConfig, wt_path: Path | None, target_sha: str | None) -> bool:
    """Safely hard-reset a real git worktree HEAD back to target_sha (e.g. rolling back an unpushed sync)."""
    target = str(target_sha or "").strip()
    if not wt_path or not target or not (wt_path / ".git").exists():
        return False
    env = build_subprocess_env(cfg)
    check_proc = _run(
        ["git", "cat-file", "-e", f"{target}^{{commit}}"],
        cwd=wt_path,
        env=env,
        timeout=30,
        check=False,
    )
    if check_proc.returncode != 0:
        return False
    _run(["git", "reset", "--hard", target], cwd=wt_path, env=env, timeout=60)
    return True


def merge_default_into_worktree(
    cfg: AppConfig,
    project: ProjectConfig,
    wt_path: Path,
    branch: str,
    *,
    push: bool = True,
) -> tuple[bool, str, str]:
    """Sync worktree with latest origin/<default_branch> via 3-way merge (or rebase when merge_method='rebase').

    Returns (did_sync, head_sha, origin_base_sha).
    Raises MergeConflictError on conflict (after aborting), or RuntimeError on non-conflict sync failures.
    """
    if not wt_path or not (wt_path / ".git").exists():
        return False, "", ""
    env = build_subprocess_env(cfg)
    repo_dir = ensure_clean_mirror(cfg, project)
    origin_ref = f"origin/{project.default_branch}"
    origin_sha = _run(["git", "rev-parse", origin_ref], cwd=repo_dir, env=env, timeout=30).stdout.strip()
    head_sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, env=env, timeout=30).stdout.strip()

    anc = _run(
        ["git", "merge-base", "--is-ancestor", origin_sha, head_sha],
        cwd=wt_path,
        env=env,
        timeout=30,
        check=False,
    )
    if anc.returncode == 0:
        return False, head_sha, origin_sha

    merge_method = str(getattr(getattr(cfg, "pipeline", None), "merge_method", "squash") or "squash").strip().lower()
    use_rebase = merge_method == "rebase"
    if use_rebase:
        log.warning(
            "Project %s uses pipeline.merge_method='rebase'; syncing worktree via git rebase. "
            "Recommend 'squash' or 'merge' so merge queue uses incremental 3-way git merge without replaying historical conflicts.",
            project.id,
        )
        sync_proc = _run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "rebase", origin_sha],
            cwd=wt_path,
            env=env,
            timeout=120,
            check=False,
        )
    else:
        sync_proc = _run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "merge", "--no-edit", origin_sha],
            cwd=wt_path,
            env=env,
            timeout=120,
            check=False,
        )

    if sync_proc.returncode != 0:
        status_raw = _run(["git", "status", "--short"], cwd=wt_path, env=env, timeout=30, check=False).stdout
        status_out = status_raw.strip()
        raw_err = (sync_proc.stderr or sync_proc.stdout or "").strip()[-800:]
        detail = ((status_out + "\n") if status_out else "") + raw_err
        conflict_codes = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
        has_conflict_status = any(
            len(line) >= 2 and line[:2] in conflict_codes
            for line in status_raw.splitlines()
        )
        combined_err = "\n".join(part for part in (sync_proc.stderr or "", sync_proc.stdout or "") if part)
        has_conflict = has_conflict_status or ("CONFLICT" in combined_err)
        if use_rebase:
            _run(["git", "rebase", "--abort"], cwd=wt_path, env=env, timeout=30, check=False)
            if has_conflict:
                raise MergeConflictError(f"与最新 `{project.default_branch}` 存在合并冲突，已自动中止 rebase：\n{detail.strip()}")
            raise RuntimeError(f"rebase 失败（目标 `{project.default_branch}`），已自动中止 rebase：\n{detail.strip()}")
        _run(["git", "merge", "--abort"], cwd=wt_path, env=env, timeout=30, check=False)
        if has_conflict:
            raise MergeConflictError(f"与最新 `{project.default_branch}` 存在合并冲突，已自动中止合并：\n{detail.strip()}")
        raise RuntimeError(f"合并失败（目标 `{project.default_branch}`），已自动中止合并：\n{detail.strip()}")

    new_head = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, env=env, timeout=30).stdout.strip()
    if push:
        _push_branch_force_with_lease(wt_path, branch, env)
    return True, new_head, origin_sha


def rebase_worktree_onto_default(
    cfg: AppConfig,
    project: ProjectConfig,
    wt_path: Path,
    branch: str,
    *,
    push: bool = True,
) -> tuple[bool, str, str]:
    """Compatibility wrapper delegating to `merge_default_into_worktree`."""
    return merge_default_into_worktree(cfg, project, wt_path, branch, push=push)


def resolve_pr_merge_commit(
    cfg: AppConfig,
    project: ProjectConfig,
    pr_number: int,
    *,
    attempts: int = 5,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Resolve the exact 40-char mergeCommit.oid for a PR from GitHub with bounded retry."""
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    run_cwd = repo_dir if repo_dir.is_dir() else None
    last_oid = ""
    total = max(1, int(attempts))
    for i in range(total):
        proc = _run(
            [
                "gh", "pr", "view", str(pr_number),
                "--repo", project.repository,
                "--json", "state,mergeCommit,headRefOid",
            ],
            cwd=run_cwd,
            env=env,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0:
            try:
                info = json.loads(proc.stdout or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                info = {}
            mc = info.get("mergeCommit") if isinstance(info, dict) else None
            oid = str(mc.get("oid") or "").strip() if isinstance(mc, dict) else ""
            last_oid = oid
            if _SHA40_RE.fullmatch(oid):
                return oid
        if i + 1 < total:
            sleep(min(2.0, 0.5 * (i + 1)))
    raise MergeShaUnverifiedError(
        f"无法通过 GitHub 确认 PR #{pr_number} 的合并提交 SHA（mergeCommit.oid={last_oid!r}）"
    )


def ensure_commit_in_mirror(cfg: AppConfig, project: ProjectConfig, sha: str) -> Path:
    """Verify `sha` exists as a commit object in the local mirror, fetching it once if needed."""
    target = str(sha or "").strip()
    if not _SHA40_RE.fullmatch(target):
        raise MergeShaUnverifiedError(f"非法的合并提交 SHA：{target!r}")
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    if not (repo_dir / ".git").exists():
        repo_dir = ensure_clean_mirror(cfg, project)
    check_proc = _run(
        ["git", "cat-file", "-e", f"{target}^{{commit}}"],
        cwd=repo_dir,
        env=env,
        timeout=30,
        check=False,
    )
    if check_proc.returncode == 0:
        return repo_dir
    _run(
        [*_git_auth_args(), "fetch", "origin", target],
        cwd=repo_dir,
        env=env,
        timeout=120,
        check=False,
    )
    recheck = _run(
        ["git", "cat-file", "-e", f"{target}^{{commit}}"],
        cwd=repo_dir,
        env=env,
        timeout=30,
        check=False,
    )
    if recheck.returncode != 0:
        raise MergeShaUnverifiedError(
            f"本地镜像中不存在合并提交 `{target}`（已尝试 fetch origin {target} 仍失败）"
        )
    return repo_dir


def merge_pr_locked(
    cfg: AppConfig,
    project: ProjectConfig,
    pr_number: int,
    expected_head_sha: str,
) -> str:
    """Merge PR ONLY if remote head still matches the exact audited commit SHA, returning exact mergeCommit.oid."""
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    run_cwd = repo_dir if repo_dir.is_dir() else None
    method_flag = {
        "squash": "--squash",
        "merge": "--merge",
        "rebase": "--rebase",
    }.get(cfg.pipeline.merge_method, "--squash")

    already_merged = False
    merged_sha = ""
    view_proc = _run(
        [
            "gh", "pr", "view", str(pr_number),
            "--repo", project.repository,
            "--json", "state,mergeCommit,headRefOid",
        ],
        cwd=run_cwd,
        env=env,
        timeout=60,
        check=False,
    )
    if view_proc.returncode == 0:
        try:
            info = json.loads(view_proc.stdout or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            info = {}
        if isinstance(info, dict) and str(info.get("state") or "").upper() == "MERGED":
            pr_head = str(info.get("headRefOid") or "").strip()
            if expected_head_sha and pr_head and pr_head != expected_head_sha:
                raise MergeShaUnverifiedError(
                    f"PR #{pr_number} 已处于 MERGED 状态，但 headRefOid (`{pr_head[:8]}`) 与待审 SHA (`{expected_head_sha[:8]}`) 不一致"
                )
            already_merged = True
            mc = info.get("mergeCommit")
            candidate = str(mc.get("oid") or "").strip() if isinstance(mc, dict) else ""
            if _SHA40_RE.fullmatch(candidate):
                merged_sha = candidate

    if not already_merged:
        _run(
            [
                "gh", "pr", "merge", str(pr_number),
                "--repo", project.repository,
                method_flag,
                "--delete-branch",
                "--match-head-commit", expected_head_sha,
            ],
            cwd=run_cwd,
            env=env,
            timeout=90,
        )

    if not merged_sha:
        merged_sha = resolve_pr_merge_commit(cfg, project, pr_number)

    ensure_clean_mirror(cfg, project)
    ensure_commit_in_mirror(cfg, project, merged_sha)
    return merged_sha


def snapshot_worktree_head(cfg: AppConfig, wt_path: Path) -> str | None:
    """Return current HEAD commit SHA if wt_path is a git worktree, else None."""
    if not wt_path.exists() or not (wt_path / ".git").exists():
        return None
    env = build_subprocess_env(cfg)
    proc = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, env=env, timeout=30, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def verify_and_clean_worktree(
    cfg: AppConfig, wt_path: Path, expected_head_sha: str | None,
    task_id: str | None = None, project_id: str | None = None,
) -> str:
    """Validate the locked checkout before removing untracked acceptance artifacts."""
    verify_release_checkout(cfg, wt_path, expected_head_sha, task_id, project_id)
    env = build_subprocess_env(cfg)
    status = _run(["git", "status", "--porcelain"], cwd=wt_path, env=env, timeout=30).stdout
    if status:
        _run(["git", "clean", "-fd"], cwd=wt_path, env=env, timeout=30)
    return status


def verify_release_checkout(
    cfg: AppConfig, wt_path: Path, expected_head_sha: str | None,
    task_id: str | None = None, project_id: str | None = None,
) -> None:
    if task_id is not None:
        expected_path = cfg.worktrees_dir.resolve() / f"{task_id}-{project_id}"
        if wt_path is None or wt_path.resolve() != expected_path:
            raise RuntimeError("验收目录与当前任务的隔离 worktree 不一致")
    actual = snapshot_worktree_head(cfg, wt_path)
    if not actual or actual != expected_head_sha:
        raise RuntimeError(f"验收 checkout HEAD {actual} 与待合并 SHA {expected_head_sha} 不一致")
    tracked = _run(
        ["git", "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none"],
        cwd=wt_path, env=build_subprocess_env(cfg), timeout=30,
    ).stdout
    if tracked:
        raise RuntimeError(f"发布验收发现已跟踪文件变更，已阻止合并：{tracked[:400]}")


_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_MAX_UNTRACKED_PREVIEW_FILES = 20
_MAX_UNTRACKED_FILE_BYTES = 16 * 1024
_MAX_REBASE_SCAN_COMMITS = 30


def _is_valid_git_sha(sha: str | None) -> bool:
    return bool(sha and _GIT_SHA_RE.fullmatch(str(sha).strip()))


def run_git_bounded(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    max_bytes: int = 262_144,
    timeout: float = 15.0,
) -> tuple[int, bytes, bytes, bool]:
    """Run a read-only Git command with `--no-optional-locks`, strict timeout, and stdout byte cap.

    Returns `(returncode, stdout_bytes, stderr_bytes, truncated)`.
    When stdout exceeds `max_bytes`, the subprocess is terminated cleanly and `truncated=True`.
    """
    if not argv:
        raise ValueError("git argv must be non-empty")
    if argv[0] == "git":
        rest = argv[1:]
    else:
        rest = list(argv)
    if "--no-optional-locks" not in rest:
        cmd = ["git", "--no-optional-locks", *rest]
    else:
        cmd = ["git", *rest]

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    timed_out = threading.Event()
    stderr_buf = bytearray()

    def _kill_proc() -> None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        except OSError:
            pass

    def _on_timeout() -> None:
        timed_out.set()
        _kill_proc()

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                if len(stderr_buf) < 16_384:
                    stderr_buf.extend(chunk[: 16_384 - len(stderr_buf)])
        except OSError:
            pass

    timer = threading.Timer(max(0.5, float(timeout)), _on_timeout)
    timer.daemon = True
    timer.start()
    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    stdout_buf = bytearray()
    truncated = False
    limit = max(1, int(max_bytes))
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(8192)
            if not chunk:
                break
            stdout_buf.extend(chunk)
            if len(stdout_buf) > limit:
                truncated = True
                del stdout_buf[limit:]
                try:
                    proc.stdout.close()
                except OSError:
                    pass
                _kill_proc()
                break
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_proc()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
    finally:
        timer.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        err_thread.join(timeout=1.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if timed_out.is_set():
        raise TimeoutError(f"git command timed out after {timeout}s")
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, bytes(stdout_buf), bytes(stderr_buf), truncated


def _parse_numstat_bytes(raw: bytes) -> tuple[list[str], int, int, list[str]]:
    """Parse `git diff --numstat` output into `(files, lines_added, lines_deleted, binary_files)`."""
    files: list[str] = []
    binary_files: list[str] = []
    added_total = 0
    deleted_total = 0
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_s, del_s, path_s = parts
        norm_path = _normalize_numstat_path(path_s)
        if not norm_path:
            continue
        files.append(norm_path)
        if add_s == "-" and del_s == "-":
            if norm_path not in binary_files:
                binary_files.append(norm_path)
        else:
            if add_s.isdigit():
                added_total += int(add_s)
            if del_s.isdigit():
                deleted_total += int(del_s)
    return files, added_total, deleted_total, binary_files


def _is_safe_worktree_regular_file(root: Path, rel_path: str) -> Path | None:
    """Validate that `rel_path` resolves strictly inside `root`, is a regular file, and traverses no symlinks."""
    if not rel_path or rel_path.startswith("/") or "\x00" in rel_path:
        return None
    parts = Path(rel_path).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    cur = root
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    try:
        resolved = cur.resolve()
        if resolved == root or root not in resolved.parents:
            return None
        if not resolved.is_file():
            return None
        return resolved
    except OSError:
        return None


def _commit_matches_task(commit_msg: str, task_id: str, pr_number: int | None) -> bool:
    """Verify commit subject/body belongs to `task_id` or `pr_number`."""
    msg = str(commit_msg or "")
    if not msg.strip():
        return False
    tid = str(task_id or "").strip()
    if tid and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(tid)}(?![A-Za-z0-9_-])", msg, re.IGNORECASE):
        return True
    if pr_number is not None:
        try:
            pr_int = int(pr_number)
        except (TypeError, ValueError):
            pr_int = 0
        if pr_int > 0 and re.search(rf"(?:\(#{pr_int}\)|pull request #{pr_int}\b)", msg, re.IGNORECASE):
            return True
    return False


def _git_commit_exists(repo_dir: Path, sha: str, env: dict[str, str]) -> bool:
    if not _is_valid_git_sha(sha):
        return False
    rc, _, _, _ = run_git_bounded(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
        cwd=repo_dir,
        env=env,
        max_bytes=4096,
        timeout=10.0,
    )
    return rc == 0


def _git_read_commit_meta(repo_dir: Path, sha: str, env: dict[str, str]) -> tuple[list[str], str] | None:
    """Read `(parents, full_commit_message)` for `sha` via read-only git log."""
    if not _is_valid_git_sha(sha):
        return None
    rc, out, _, _ = run_git_bounded(
        ["git", "log", "-1", "--format=%P%n%B", sha],
        cwd=repo_dir,
        env=env,
        max_bytes=32_768,
        timeout=10.0,
    )
    if rc != 0:
        return None
    text = out.decode("utf-8", errors="replace")
    first_line, _, body = text.partition("\n")
    parents = [p.strip() for p in first_line.strip().split() if _is_valid_git_sha(p.strip())]
    return parents, body


def _unavailable_diff_result(
    *,
    reason: str,
    base_sha: str | None = None,
    head_sha: str | None = None,
) -> dict[str, Any]:
    return {
        "available": False,
        "source": "unavailable",
        "unavailable_reason": reason,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "range_label": "",
        "status": "",
        "diff": "",
        "file_count": 0,
        "lines_added": 0,
        "lines_deleted": 0,
        "truncated": False,
        "binary_files": [],
        "untracked_files": [],
    }


def _collect_range_diff(
    repo_dir: Path,
    env: dict[str, str],
    *,
    from_ref: str | None,
    to_ref: str,
    source: str,
    range_label: str,
    max_diff_chars: int,
    max_bytes: int,
) -> dict[str, Any]:
    """Read bounded `--numstat` and unified diff for a verified commit range (or single root commit)."""
    if from_ref is None:
        numstat_cmd = ["git", "show", "--format=", "--root", "--numstat", to_ref]
        diff_cmd = ["git", "show", "--format=", "--root", to_ref]
    else:
        numstat_cmd = ["git", "diff", "--numstat", f"{from_ref}..{to_ref}"]
        diff_cmd = ["git", "diff", f"{from_ref}..{to_ref}"]

    rc_ns, out_ns, _, trunc_ns = run_git_bounded(numstat_cmd, cwd=repo_dir, env=env, max_bytes=max_bytes, timeout=15.0)
    if rc_ns != 0 and not trunc_ns:
        return _unavailable_diff_result(reason="读取提交变更统计失败", base_sha=from_ref, head_sha=to_ref)
    files, lines_added, lines_deleted, binary_files = _parse_numstat_bytes(out_ns)

    rc_diff, out_diff, _, trunc_diff = run_git_bounded(diff_cmd, cwd=repo_dir, env=env, max_bytes=max_bytes, timeout=15.0)
    if rc_diff != 0 and not trunc_diff:
        return _unavailable_diff_result(reason="读取提交 Diff 失败", base_sha=from_ref, head_sha=to_ref)

    diff_text = out_diff.decode("utf-8", errors="replace")
    truncated = bool(trunc_ns or trunc_diff)
    if len(diff_text) > max_diff_chars:
        diff_text = diff_text[:max_diff_chars]
        truncated = True

    return {
        "available": True,
        "source": source,
        "unavailable_reason": "",
        "base_sha": from_ref if from_ref != _EMPTY_TREE_SHA else None,
        "head_sha": to_ref,
        "range_label": range_label,
        "status": "",
        "diff": diff_text,
        "file_count": len(files),
        "lines_added": lines_added,
        "lines_deleted": lines_deleted,
        "truncated": truncated,
        "binary_files": binary_files,
        "untracked_files": [],
    }


def inspect_task_diff(
    cfg: AppConfig,
    project: ProjectConfig | None,
    task: Any,
    *,
    max_diff_chars: int = 100_000,
    max_bytes: int = 262_144,
) -> dict[str, Any]:
    """Read-only, bounded full-lifecycle diff inspector across worktree, committed range, and local mirror."""
    env = build_subprocess_env(cfg)

    # 1. Alive worktree check (strict boundary validation)
    wt_raw = getattr(task, "worktree_path", None)
    if wt_raw:
        allowed_root = cfg.worktrees_dir.resolve()
        wt_path = Path(str(wt_raw)).resolve()
        if wt_path == allowed_root or allowed_root not in wt_path.parents:
            raise ValueError("invalid worktree path")
        if wt_path.is_dir() and (wt_path / ".git").exists():
            rc_sb, out_sb, _, _ = run_git_bounded(
                ["git", "status", "-sb"], cwd=wt_path, env=env, max_bytes=32_768, timeout=10.0
            )
            status_sb = out_sb.decode("utf-8", errors="replace").strip() if rc_sb == 0 else ""

            rc_porc, out_porc, _, _ = run_git_bounded(
                ["git", "status", "--porcelain"], cwd=wt_path, env=env, max_bytes=65_536, timeout=10.0
            )
            if rc_porc != 0:
                return _unavailable_diff_result(
                    reason="读取工作区状态失败",
                    base_sha=getattr(task, "base_sha", None),
                    head_sha=getattr(task, "head_sha", None),
                )
            has_uncommitted = bool(out_porc.decode("utf-8", errors="replace").strip())

            rc_head, out_head, _, _ = run_git_bounded(
                ["git", "rev-parse", "HEAD"], cwd=wt_path, env=env, max_bytes=4096, timeout=10.0
            )
            live_head = out_head.decode("utf-8", errors="replace").strip() if rc_head == 0 else None
            if not _is_valid_git_sha(live_head):
                live_head = None

            task_base = getattr(task, "base_sha", None)
            use_base = task_base.strip() if (task_base and _git_commit_exists(wt_path, task_base.strip(), env)) else None

            if use_base:
                ns_cmd = ["git", "diff", "--numstat", use_base, "--"]
                diff_cmd = ["git", "diff", use_base, "--"]
            elif live_head:
                ns_cmd = ["git", "diff", "--numstat", live_head, "--"]
                diff_cmd = ["git", "diff", live_head, "--"]
            else:
                ns_cmd = ["git", "diff", "--numstat", "--"]
                diff_cmd = ["git", "diff", "--"]

            rc_ns, out_ns, _, trunc_ns = run_git_bounded(ns_cmd, cwd=wt_path, env=env, max_bytes=max_bytes, timeout=15.0)
            if rc_ns != 0 and not trunc_ns:
                return _unavailable_diff_result(
                    reason="读取工作区变更统计失败",
                    base_sha=use_base or task_base,
                    head_sha=live_head,
                )
            tracked_files, lines_added, lines_deleted, binary_files = _parse_numstat_bytes(out_ns)

            rc_diff, out_diff, _, trunc_diff = run_git_bounded(diff_cmd, cwd=wt_path, env=env, max_bytes=max_bytes, timeout=15.0)
            if rc_diff != 0 and not trunc_diff:
                return _unavailable_diff_result(
                    reason="读取工作区代码 Diff 失败",
                    base_sha=use_base or task_base,
                    head_sha=live_head,
                )
            diff_text = out_diff.decode("utf-8", errors="replace")
            truncated = bool(trunc_ns or trunc_diff)

            # Read-only untracked new files preview (NEVER runs `git add -N`)
            rc_ls, out_ls, _, trunc_ls = run_git_bounded(
                ["git", "ls-files", "--others", "--exclude-standard", "-z"],
                cwd=wt_path,
                env=env,
                max_bytes=65_536,
                timeout=10.0,
            )
            untracked_files: list[str] = []
            untracked_chunks: list[str] = []
            if rc_ls == 0 or trunc_ls:
                if trunc_ls:
                    truncated = True
                raw_paths = [
                    p.decode("utf-8", errors="replace")
                    for p in out_ls.split(b"\x00")
                    if p
                ]
                tracked_set = set(tracked_files)
                safe_entries: list[tuple[str, Path]] = []
                for rel in raw_paths:
                    safe_path = _is_safe_worktree_regular_file(wt_path, rel)
                    if safe_path is None:
                        continue
                    untracked_files.append(rel)
                    safe_entries.append((rel, safe_path))
                if len(safe_entries) > _MAX_UNTRACKED_PREVIEW_FILES:
                    truncated = True

                cur_chars = len(diff_text)
                for idx, (rel, safe_path) in enumerate(safe_entries):
                    if idx >= _MAX_UNTRACKED_PREVIEW_FILES:
                        break
                    try:
                        with safe_path.open("rb") as fh:
                            raw_file = fh.read(_MAX_UNTRACKED_FILE_BYTES + 1)
                    except OSError:
                        continue
                    is_file_trunc = len(raw_file) > _MAX_UNTRACKED_FILE_BYTES
                    if is_file_trunc:
                        raw_file = raw_file[:_MAX_UNTRACKED_FILE_BYTES]
                        truncated = True
                    if b"\x00" in raw_file:
                        if rel not in binary_files:
                            binary_files.append(rel)
                        preview = (
                            f"diff --git a/{rel} b/{rel}\n"
                            f"new file mode 100644\n"
                            f"Binary files /dev/null and b/{rel} differ\n"
                        )
                    else:
                        text_content = raw_file.decode("utf-8", errors="replace")
                        file_lines = text_content.splitlines()
                        lines_added += len(file_lines)
                        if file_lines:
                            body_lines = "\n".join(f"+{ln}" for ln in file_lines)
                            preview = (
                                f"diff --git a/{rel} b/{rel}\n"
                                f"new file mode 100644\n"
                                f"--- /dev/null\n"
                                f"+++ b/{rel}\n"
                                f"@@ -0,0 +1,{len(file_lines)} @@\n"
                                f"{body_lines}\n"
                            )
                            if is_file_trunc:
                                preview += "\\ ... (单文件预览已截断)\n"
                        else:
                            preview = f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n"
                    if cur_chars + len(preview) + 1 > max_diff_chars:
                        truncated = True
                        break
                    untracked_chunks.append(preview)
                    cur_chars += len(preview) + 1

                extra_file_count = sum(1 for rel in untracked_files if rel not in tracked_set)
            else:
                extra_file_count = 0

            if untracked_chunks:
                sep = "\n" if (diff_text and not diff_text.endswith("\n")) else ""
                diff_text = f"{diff_text}{sep}" + "".join(untracked_chunks)

            if len(diff_text) > max_diff_chars:
                diff_text = diff_text[:max_diff_chars]
                truncated = True

            if has_uncommitted or untracked_files:
                source = "worktree_vs_base"
                range_label = f"{use_base[:8]}..工作区" if use_base else "工作区"
            elif use_base and live_head and use_base != live_head:
                source = "committed_range"
                range_label = f"{use_base[:8]}..{live_head[:8]}"
            else:
                source = "worktree_vs_base"
                range_label = f"{use_base[:8]}..工作区" if use_base else "工作区"

            return {
                "available": True,
                "source": source,
                "unavailable_reason": "",
                "base_sha": use_base,
                "head_sha": live_head,
                "range_label": range_label,
                "status": status_sb,
                "diff": diff_text,
                "file_count": len(tracked_files) + extra_file_count,
                "lines_added": lines_added,
                "lines_deleted": lines_deleted,
                "truncated": truncated,
                "binary_files": binary_files,
                "untracked_files": untracked_files,
            }

    # 2. Worktree absent: fallback to local mirror with commit ownership verification
    task_status = str(getattr(task, "status", "") or "").upper()
    task_id = str(getattr(task, "id", "") or "")
    pr_number = getattr(task, "pr_number", None)
    merged_sha = str(getattr(task, "merged_sha", None) or "").strip() or None
    base_sha = str(getattr(task, "base_sha", None) or "").strip() or None
    head_sha = str(getattr(task, "head_sha", None) or "").strip() or None

    if project is None:
        if task_status in {"QUEUED", "PLANNING", "AWAITING_GO"}:
            return _unavailable_diff_result(reason="任务尚未进入开发阶段，暂无代码变更")
        return _unavailable_diff_result(reason="任务未关联有效项目配置，无法读取本地镜像变更")

    repos_root = cfg.repos_dir.resolve()
    mirror_dir = (cfg.repos_dir / project.id).resolve()
    if mirror_dir == repos_root or repos_root not in mirror_dir.parents or not (mirror_dir / ".git").exists():
        if task_status in {"QUEUED", "PLANNING", "AWAITING_GO"}:
            return _unavailable_diff_result(reason="任务尚未进入开发阶段，暂无代码变更")
        return _unavailable_diff_result(
            reason="工作区已清理且本地项目镜像不存在，请先同步项目镜像或通过关联 PR 查看变更",
            base_sha=base_sha,
            head_sha=merged_sha or head_sha,
        )

    if merged_sha:
        if not _git_commit_exists(mirror_dir, merged_sha, env):
            return _unavailable_diff_result(
                reason="本地镜像中未找到合并提交，请先同步项目镜像或通过关联 PR 查看变更",
                base_sha=base_sha,
                head_sha=merged_sha,
            )
        meta = _git_read_commit_meta(mirror_dir, merged_sha, env)
        if meta is None:
            return _unavailable_diff_result(
                reason="无法读取合并提交元信息，请通过关联 PR 查看精确变更",
                base_sha=base_sha,
                head_sha=merged_sha,
            )
        parents, commit_msg = meta
        # 2a. Merge commit (2+ parents)
        if len(parents) >= 2:
            owned = _commit_matches_task(commit_msg, task_id, pr_number)
            if not owned:
                p2_meta = _git_read_commit_meta(mirror_dir, parents[1], env)
                if p2_meta is not None:
                    owned = _commit_matches_task(p2_meta[1], task_id, pr_number)
            if not owned:
                return _unavailable_diff_result(
                    reason="合并提交归属无法核实，请通过关联 PR 查看精确变更",
                    base_sha=base_sha,
                    head_sha=merged_sha,
                )
            return _collect_range_diff(
                mirror_dir,
                env,
                from_ref=parents[0],
                to_ref=merged_sha,
                source="merged_commit",
                range_label=f"{parents[0][:8]}..{merged_sha[:8]}",
                max_diff_chars=max_diff_chars,
                max_bytes=max_bytes,
            )

        # 2b. Single-parent / root commit in rebase mode
        if str(getattr(cfg.pipeline, "merge_method", "squash")).strip().lower() == "rebase":
            matched_chain: list[tuple[str, str | None]] = []
            cur_sha = merged_sha
            for _ in range(_MAX_REBASE_SCAN_COMMITS):
                cur_meta = _git_read_commit_meta(mirror_dir, cur_sha, env)
                if cur_meta is None:
                    break
                cur_parents, cur_msg = cur_meta
                if not _commit_matches_task(cur_msg, task_id, pr_number):
                    break
                first_parent = cur_parents[0] if cur_parents else None
                matched_chain.append((cur_sha, first_parent))
                if not first_parent:
                    break
                if base_sha and (first_parent == base_sha or first_parent.startswith(base_sha)):
                    break
                cur_sha = first_parent

            if not matched_chain:
                return _unavailable_diff_result(
                    reason="合并提交归属无法核实，请通过关联 PR 查看精确变更",
                    base_sha=base_sha,
                    head_sha=merged_sha,
                )
            _oldest_sha, oldest_parent = matched_chain[-1]
            src_kind = "committed_range" if len(matched_chain) > 1 else "merged_commit"
            if oldest_parent:
                return _collect_range_diff(
                    mirror_dir,
                    env,
                    from_ref=oldest_parent,
                    to_ref=merged_sha,
                    source=src_kind,
                    range_label=f"{oldest_parent[:8]}..{merged_sha[:8]}",
                    max_diff_chars=max_diff_chars,
                    max_bytes=max_bytes,
                )
            from_root = None if len(matched_chain) == 1 else _EMPTY_TREE_SHA
            return _collect_range_diff(
                mirror_dir,
                env,
                from_ref=from_root,
                to_ref=merged_sha,
                source=src_kind,
                range_label=f"root..{merged_sha[:8]}",
                max_diff_chars=max_diff_chars,
                max_bytes=max_bytes,
            )

        # 2c. Single-parent / root squash commit
        if not _commit_matches_task(commit_msg, task_id, pr_number):
            return _unavailable_diff_result(
                reason="合并提交归属无法核实，请通过关联 PR 查看精确变更",
                base_sha=base_sha,
                head_sha=merged_sha,
            )
        if parents:
            return _collect_range_diff(
                mirror_dir,
                env,
                from_ref=parents[0],
                to_ref=merged_sha,
                source="merged_commit",
                range_label=f"{parents[0][:8]}..{merged_sha[:8]}",
                max_diff_chars=max_diff_chars,
                max_bytes=max_bytes,
            )
        return _collect_range_diff(
            mirror_dir,
            env,
            from_ref=None,
            to_ref=merged_sha,
            source="merged_commit",
            range_label=f"root..{merged_sha[:8]}",
            max_diff_chars=max_diff_chars,
            max_bytes=max_bytes,
        )

    # 2d. Unmerged historical task whose base_sha and head_sha both exist in local mirror
    if base_sha and head_sha and base_sha != head_sha:
        if _git_commit_exists(mirror_dir, base_sha, env) and _git_commit_exists(mirror_dir, head_sha, env):
            head_meta = _git_read_commit_meta(mirror_dir, head_sha, env)
            owned = bool(head_meta and _commit_matches_task(head_meta[1], task_id, pr_number))
            if not owned:
                branch_name = str(getattr(task, "branch_name", None) or "").strip()
                if branch_name and not branch_name.startswith("-"):
                    rc_br, out_br, _, _ = run_git_bounded(
                        ["git", "rev-parse", "--verify", f"refs/heads/{branch_name}"],
                        cwd=mirror_dir,
                        env=env,
                        max_bytes=4096,
                        timeout=10.0,
                    )
                    if rc_br == 0 and out_br.decode("utf-8", errors="replace").strip() == head_sha:
                        owned = True
            if owned:
                return _collect_range_diff(
                    mirror_dir,
                    env,
                    from_ref=base_sha,
                    to_ref=head_sha,
                    source="committed_range",
                    range_label=f"{base_sha[:8]}..{head_sha[:8]}",
                    max_diff_chars=max_diff_chars,
                    max_bytes=max_bytes,
                )

    if task_status in {"QUEUED", "PLANNING", "AWAITING_GO"}:
        return _unavailable_diff_result(reason="任务尚未进入开发阶段，暂无代码变更")
    return _unavailable_diff_result(
        reason="工作区已清理且未找到可核实的提交记录",
        base_sha=base_sha,
        head_sha=head_sha,
    )
