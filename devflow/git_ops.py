"""Git mirror, isolated worktree, independent test runner, and GitHub PR operations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env


@dataclass
class TestReport:
    __test__ = False
    passed: bool
    summary: str
    output: str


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
    return wt_path, branch, base_sha


def remove_worktree(cfg: AppConfig, project: ProjectConfig, wt_path: Path | None) -> None:
    if not wt_path:
        return
    env = build_subprocess_env(cfg)
    repo_dir = cfg.repos_dir / project.id
    if (repo_dir / ".git").exists():
        _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_dir, env=env, check=False)
        _run(["git", "worktree", "prune"], cwd=repo_dir, env=env, check=False)
    shutil.rmtree(wt_path, ignore_errors=True)


def commit_worktree_changes(
    cfg: AppConfig,
    wt_path: Path,
    base_sha: str,
    commit_message: str,
) -> tuple[str, str, str]:
    """Stage all changes, commit if dirty, and return (head_sha, diff_text, diff_hash)."""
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
    diff_text = _run(["git", "diff", f"{base_sha}..{head_sha}"], cwd=wt_path, env=env, timeout=60).stdout
    diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest() if diff_text.strip() else ""
    return head_sha, diff_text, diff_hash


def run_project_tests(cfg: AppConfig, project: ProjectConfig, wt_path: Path) -> TestReport:
    """Independently run all configured test commands (never trust model self-reports)."""
    if not project.test_commands:
        return TestReport(passed=True, summary="未配置测试命令（跳过）", output="")

    env = build_subprocess_env(cfg)
    outputs: list[str] = []
    all_passed = True
    results_brief: list[str] = []

    for cmd in project.test_commands:
        cmd_str = " ".join(cmd)
        try:
            proc = _run(list(cmd), cwd=wt_path, env=env, timeout=300, check=False)
            ok = proc.returncode == 0
            results_brief.append(f"{'✅' if ok else '❌'} `{cmd_str}` (rc={proc.returncode})")
            outputs.append(f"$ {cmd_str}\n[exit={proc.returncode}]\n{proc.stdout}\n{proc.stderr}")
            if not ok:
                all_passed = False
                break
        except Exception as exc:
            all_passed = False
            results_brief.append(f"❌ `{cmd_str}` ({exc})")
            outputs.append(f"$ {cmd_str}\n[EXCEPTION] {exc}")
            break

    return TestReport(
        passed=all_passed,
        summary="; ".join(results_brief),
        output="\n\n".join(outputs),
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
    _run([*_git_auth_args(), "push", "--force-with-lease", "origin", f"HEAD:refs/heads/{branch}"],
         cwd=wt_path, env=env, timeout=120)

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


def merge_pr_locked(
    cfg: AppConfig,
    project: ProjectConfig,
    pr_number: int,
    expected_head_sha: str,
) -> str:
    """Merge PR ONLY if remote head still matches the exact audited commit SHA."""
    env = build_subprocess_env(cfg)
    method_flag = {
        "squash": "--squash",
        "merge": "--merge",
        "rebase": "--rebase",
    }.get(cfg.pipeline.merge_method, "--squash")

    _run(
        [
            "gh", "pr", "merge", str(pr_number),
            "--repo", project.repository,
            method_flag,
            "--delete-branch",
            "--match-head-commit", expected_head_sha,
        ],
        cwd=cfg.repos_dir / project.id,
        env=env,
        timeout=90,
    )
    # Sync local mirror to the merged main commit
    repo_dir = ensure_clean_mirror(cfg, project)
    merged_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, timeout=30).stdout.strip()
    return merged_sha
