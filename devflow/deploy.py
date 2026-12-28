"""Generic post-merge deployment drivers, GitHub Workflow release runner, and live verification."""
from __future__ import annotations

from contextlib import contextmanager
import fnmatch
import hashlib
import json
import logging
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator
from urllib.request import ProxyHandler, Request, build_opener

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env

log = logging.getLogger("devflow.deploy")

DEPLOY_DRIVERS = {"none", "command", "ssh_artifact", "rayctl_ssh", "github_workflow"}

_SECRET_TOKEN_RE = re.compile(
    r"(?:ghp_[A-Za-z0-9_]+|gho_[A-Za-z0-9_]+|ghu_[A-Za-z0-9_]+|ghs_[A-Za-z0-9_]+|"
    r"github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)
_SECRET_KV_RE = re.compile(
    r"\b(token|secret|password|passwd|api[_-]?key|access[_-]?key)\s*([:=])\s*([^\s,;\"'`]+)",
    re.IGNORECASE,
)


class ReleaseExecutionError(RuntimeError):
    """Raised when a post-merge release recipe fails, carrying structured execution metadata."""

    def __init__(self, message: str, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result: dict[str, Any] = dict(result or {})
        self.result.setdefault("ok", False)
        self.result.setdefault("error", message)


def _sanitize_log_text(text: str) -> str:
    cleaned = _SECRET_TOKEN_RE.sub("<redacted>", str(text or ""))
    cleaned = _SECRET_KV_RE.sub(r"\1\2<redacted>", cleaned)
    return cleaned


def _tail_lines(text: str, max_lines: int = 60, max_chars: int = 6000) -> str:
    lines = _sanitize_log_text(text).splitlines()
    tail = "\n".join(lines[-max(1, int(max_lines)):]).strip()
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _run_retry(argv, *, env, timeout, attempts=1, cwd=None):
    last = None
    for i in range(max(1, attempts)):
        last = subprocess.run(
            argv,
            env=env,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            timeout=timeout,
            shell=False,
        )
        if last.returncode == 0:
            return last
        if i + 1 < attempts:
            time.sleep(min(15, 3 * (i + 1)))
    return last


def _subst(value: Any, vals: dict[str, Any]) -> str:
    return str(value).format(**vals)


def _template_vals(
    project: ProjectConfig | None,
    merged_sha: str,
    params: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    vals: dict[str, Any] = {
        "sha": merged_sha,
        "short_sha": merged_sha[:8],
        "branch": project.default_branch if project else "main",
        "project_id": project.id if project else "project",
    }
    if params:
        for k, v in params.items():
            if v is not None:
                vals[str(k)] = _stringify_input(v)
    if extra:
        vals.update(extra)
    return vals


def _stringify_input(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@contextmanager
def _checkout_sha_if_moved(
    cfg: AppConfig,
    repo_dir: Path,
    merged_sha: str,
) -> Iterator[Path]:
    """Use a temporary detached worktree at `merged_sha` if `repo_dir` HEAD has advanced."""
    if not repo_dir or not (repo_dir / ".git").exists():
        yield repo_dir
        return
    target_sha = str(merged_sha or "").strip()
    if not target_sha:
        raise ReleaseExecutionError(
            "无法确认目标提交（为空）存在，已暂停发布（禁止退回默认分支 HEAD）"
        )
    env = build_subprocess_env(cfg)
    head_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        shell=False,
    )
    if head_proc.returncode != 0:
        raise ReleaseExecutionError(
            f"无法确认目标提交 {target_sha} 存在（git rev-parse HEAD 失败），已暂停发布（禁止退回默认分支 HEAD）"
        )
    current_head = (head_proc.stdout or "").strip()
    if current_head == target_sha:
        yield repo_dir
        return
    exists_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "cat-file", "-e", f"{target_sha}^{{commit}}"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        shell=False,
    )
    if exists_proc.returncode != 0:
        raise ReleaseExecutionError(
            f"无法确认目标提交 {target_sha} 存在，已暂停发布（禁止退回默认分支 HEAD）"
        )

    tmp_root = Path(tempfile.mkdtemp(prefix=f"devflow-release-{target_sha[:8]}-"))
    wt_dir = tmp_root / "wt"
    add_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "add", "--detach", str(wt_dir), target_sha],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        shell=False,
    )
    if add_proc.returncode != 0:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise ReleaseExecutionError(
            f"无法检出目标提交 {target_sha[:8]} 到临时工作区，已暂停发布："
            f"{(add_proc.stderr or add_proc.stdout).strip()[-300:]}"
        )
    try:
        yield wt_dir
    finally:
        subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt_dir)],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            shell=False,
        )
        shutil.rmtree(tmp_root, ignore_errors=True)


def _deploy_command(cfg, deploy, repo_dir, sha, project, params=None):
    vals = _template_vals(project, sha, params)
    env = build_subprocess_env(cfg)
    env.update({str(k): _subst(v, vals) for k, v in (deploy.get("env") or {}).items()})
    summaries = []
    with _checkout_sha_if_moved(cfg, repo_dir, sha) as work_dir:
        for command in deploy.get("commands", []):
            argv = [_subst(x, vals) for x in command]
            proc = _run_retry(
                argv,
                env=env,
                cwd=work_dir,
                timeout=int(deploy.get("timeout_sec", 300)),
                attempts=int(deploy.get("retry_attempts", 1)),
            )
            if proc.returncode != 0:
                raise RuntimeError(f"deploy command failed: {argv[0]}")
            summaries.append(" ".join(shlex.quote(x) for x in argv))
    return f"已合入 `{project.default_branch}` (`{sha[:8]}`)，执行部署步骤: " + "; ".join(summaries)


def _deploy_ssh_artifact(cfg, deploy, repo_dir, merged_sha, project=None, params=None):
    project_id = project.id if project else "project"
    env = build_subprocess_env(cfg)
    remote_bin = str(deploy["remote_bin"])
    short = merged_sha[:8]
    with _checkout_sha_if_moved(cfg, repo_dir, merged_sha) as work_dir:
        with tempfile.TemporaryDirectory(prefix="devflow-build-") as tmp:
            local_bin = Path(tmp) / str(deploy.get("artifact_name") or Path(remote_bin).name)
            vals = _template_vals(project, merged_sha, params, extra={"output": str(local_bin)})
            build_cmd = [_subst(x, vals) for x in deploy.get("build_cmd", ["go", "build", "-o", "{output}", "."])]
            build_env = dict(env)
            build_env.update({str(k): _subst(v, vals) for k, v in (deploy.get("build_env") or {}).items()})
            proc = subprocess.run(
                build_cmd,
                cwd=str(work_dir),
                env=build_env,
                text=True,
                capture_output=True,
                timeout=int(deploy.get("build_timeout_sec", 300)),
                shell=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"artifact build failed: {(proc.stderr or proc.stdout)[-500:]}")
            local_hash = hashlib.sha256(local_bin.read_bytes()).hexdigest()
            host, port = str(deploy["ssh_host"]), str(deploy.get("ssh_port", 22))
            remote_tmp = f"/tmp/{project_id}-{short}.new"
            scp = _run_retry(
                ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-P", port, str(local_bin), f"{host}:{remote_tmp}"],
                env=env,
                timeout=120,
                attempts=int(deploy.get("retry_attempts", 8)),
            )
            if scp.returncode != 0:
                raise RuntimeError("artifact upload failed")
            smoke_vals = _template_vals(project, merged_sha, params, extra={"remote_bin": remote_bin})
            smoke = str(deploy.get("smoke_cmd", "")).format(**smoke_vals) if deploy.get("smoke_cmd") else ""
            remote_staging = f"{remote_bin}.staging.{short}"
            cmd = (
                f"set -e; sudo cp {shlex.quote(remote_tmp)} {shlex.quote(remote_staging)}; "
                f"sudo chmod 0755 {shlex.quote(remote_staging)}; sudo mv -f {shlex.quote(remote_staging)} {shlex.quote(remote_bin)}; "
                f"rm -f {shlex.quote(remote_tmp)}; sha256sum {shlex.quote(remote_bin)} | awk '{{print $1}}'"
                + (f"; {smoke}" if smoke else "")
            )
            ssh = _run_retry(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-p", port, host, cmd],
                env=env,
                timeout=120,
                attempts=int(deploy.get("retry_attempts", 8)),
            )
            if ssh.returncode != 0:
                raise RuntimeError("remote install or smoke test failed")
            remote_hash = next((x.strip() for x in (ssh.stdout or "").splitlines() if len(x.strip()) == 64), "")
            if remote_hash and remote_hash != local_hash:
                raise RuntimeError(f"SHA256 mismatch: local={local_hash} remote={remote_hash}")
    return f"已合入 `{project.default_branch if project else 'main'}` (`{short}`) 并部署 `{remote_bin}` (sha256=`{local_hash[:12]}`)。"


def _resolve_verify_tag_candidates(
    verify: dict[str, Any],
    recipe: dict[str, Any],
    project: ProjectConfig,
    merged_sha: str,
    params: dict[str, Any],
) -> list[str]:
    vals = _template_vals(project, merged_sha, params)
    tpl = str(verify.get("tag_template") or recipe.get("tag_template") or "").strip()
    if tpl:
        try:
            rendered = tpl.format(**vals).strip()
        except KeyError as exc:
            raise ReleaseExecutionError(f"verify.tag_template 缺少占位变量 {exc}") from exc
        return [rendered] if rendered else []
    tag_val = str(params.get("tag") or "").strip()
    if tag_val:
        return [tag_val]
    version_val = str(params.get("version") or "").strip()
    if version_val:
        if version_val.startswith("v"):
            return [version_val]
        return [f"v{version_val}", version_val]
    return []


def run_github_workflow_release(
    cfg: AppConfig,
    project: ProjectConfig,
    recipe: dict[str, Any],
    merged_sha: str,
    params: dict[str, Any] | None = None,
    *,
    recipe_name: str = "",
    runner_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Trigger a GitHub Actions workflow_dispatch release, poll completion, and run post-release verification."""
    exec_run = runner_fn or subprocess.run
    sleep = sleep_fn or time.sleep
    clock = clock_fn or time.monotonic
    env = build_subprocess_env(cfg)
    params_clean = dict(params or {})

    workflow = str(recipe.get("workflow") or "").strip()
    if not workflow:
        raise ReleaseExecutionError("github_workflow recipe 缺少必填字段 `workflow`")

    repo = project.repository
    vals = _template_vals(project, merged_sha, params_clean)
    raw_ref = str(recipe.get("ref") or "").strip()
    ref = _subst(raw_ref, vals) if raw_ref else project.default_branch

    sha_input = str(recipe.get("sha_input") or "").strip()
    if "strict_head_sha" in recipe and recipe["strict_head_sha"] is not None:
        strict_head_sha = bool(recipe["strict_head_sha"])
    else:
        strict_head_sha = not bool(sha_input)

    timeout_sec = max(1, int(recipe.get("timeout_sec", 1800)))
    poll_interval_sec = max(1, int(recipe.get("poll_interval_sec", 10)))
    discover_timeout_sec = max(1, min(timeout_sec, int(recipe.get("discover_timeout_sec", 60))))
    fail_log_lines = max(1, int(recipe.get("fail_log_lines", 60)))

    result: dict[str, Any] = {
        "ok": False,
        "driver": "github_workflow",
        "recipe": recipe_name or str(recipe.get("name") or ""),
        "workflow": workflow,
        "repository": repo,
        "ref": ref,
        "merged_sha": merged_sha,
        "params": params_clean,
        "run_id": None,
        "run_url": None,
        "head_sha": None,
        "conclusion": None,
        "release_tag": None,
        "release_url": None,
        "verify": None,
        "failed_log_tail": "",
        "summary": "",
        "error": "",
    }

    def _run_gh(argv: list[str], *, timeout: int = 30):
        return exec_run(
            argv,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            shell=False,
        )

    def _list_runs() -> list[dict[str, Any]]:
        proc = _run_gh([
            "gh", "run", "list",
            "--repo", repo,
            "--workflow", workflow,
            "--event", "workflow_dispatch",
            "--limit", "10",
            "--json", "databaseId,headSha,status,conclusion,createdAt,url",
        ])
        if proc.returncode != 0:
            err = _sanitize_log_text((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip())[:400]
            result["error"] = f"gh run list 失败: {err}"
            raise ReleaseExecutionError(result["error"], result)
        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            return []
        parsed = json.loads(raw_out)
        return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []

    # (a) Record existing run IDs prior to dispatch
    existing_runs = _list_runs()
    existing_ids = {int(r["databaseId"]) for r in existing_runs if r.get("databaseId") is not None}

    # (b) Dispatch workflow on ref (default_branch) with typed inputs
    dispatch_inputs: dict[str, Any] = {}
    if isinstance(recipe.get("static_inputs"), dict):
        dispatch_inputs.update(recipe["static_inputs"])
    dispatch_inputs.update(params_clean)
    if sha_input:
        dispatch_inputs[sha_input] = merged_sha

    dispatch_cmd = ["gh", "workflow", "run", workflow, "--repo", repo, "--ref", ref]
    for k, v in dispatch_inputs.items():
        if v is None:
            continue
        dispatch_cmd.extend(["-f", f"{k}={_stringify_input(v)}"])

    disp_proc = _run_gh(dispatch_cmd, timeout=60)
    if disp_proc.returncode != 0:
        err = _sanitize_log_text((disp_proc.stderr or disp_proc.stdout or f"exit {disp_proc.returncode}").strip())[:500]
        result["error"] = f"触发 GitHub Workflow `{workflow}` 失败: {err}"
        raise ReleaseExecutionError(result["error"], result)

    # (c) Poll gh run list to discover the newly created workflow_dispatch run
    start_t = clock()
    total_deadline = start_t + timeout_sec
    discover_deadline = start_t + discover_timeout_sec
    new_run: dict[str, Any] | None = None
    while True:
        runs = _list_runs()
        candidates = [
            r for r in runs
            if r.get("databaseId") is not None and int(r["databaseId"]) not in existing_ids
        ]
        if candidates:
            exact = [r for r in candidates if str(r.get("headSha") or "") == merged_sha]
            new_run = exact[0] if exact else candidates[0]
            break
        now = clock()
        if now >= discover_deadline or now >= total_deadline:
            result["error"] = (
                f"触发 GitHub Workflow `{workflow}` 后在 {discover_timeout_sec}s 内未发现新的 workflow_dispatch 运行记录"
            )
            raise ReleaseExecutionError(result["error"], result)
        sleep(min(poll_interval_sec, max(0.0, discover_deadline - now)))

    run_id = int(new_run["databaseId"])
    run_url = str(new_run.get("url") or "")
    run_head_sha = str(new_run.get("headSha") or "")
    result["run_id"] = run_id
    result["run_url"] = run_url
    result["head_sha"] = run_head_sha

    if strict_head_sha and merged_sha and run_head_sha != merged_sha:
        result["error"] = (
            f"Workflow run #{run_id} 的 headSha (`{run_head_sha[:12] or '空'}`) 与本次合并提交 "
            f"`merged_sha` (`{merged_sha[:12]}`) 不一致（分支 `{ref}` 可能已合入新提交），已拦截发布。"
            "请为该 recipe 配置 `sha_input` 显式传入提交 SHA，或人工核实后处理。"
        )
        raise ReleaseExecutionError(result["error"], result)

    # (d) Poll gh run view until status == completed
    view_data: dict[str, Any] = dict(new_run)
    while str(view_data.get("status") or "").lower() != "completed":
        now = clock()
        if now >= total_deadline:
            result["error"] = (
                f"GitHub Workflow `{workflow}` (run #{run_id}) 轮询超时（超过 {timeout_sec}s 仍未完成）"
                + (f"：{run_url}" if run_url else "")
            )
            raise ReleaseExecutionError(result["error"], result)
        view_proc = _run_gh([
            "gh", "run", "view", str(run_id),
            "--repo", repo,
            "--json", "databaseId,status,conclusion,url,headSha",
        ])
        if view_proc.returncode != 0:
            err = _sanitize_log_text((view_proc.stderr or view_proc.stdout or f"exit {view_proc.returncode}").strip())[:400]
            result["error"] = f"查询 Workflow run #{run_id} 状态失败: {err}"
            raise ReleaseExecutionError(result["error"], result)
        view_data = json.loads((view_proc.stdout or "{}").strip() or "{}")
        if view_data.get("url"):
            run_url = str(view_data["url"])
            result["run_url"] = run_url
        if view_data.get("headSha"):
            run_head_sha = str(view_data["headSha"])
            result["head_sha"] = run_head_sha
        if strict_head_sha and merged_sha and run_head_sha and run_head_sha != merged_sha:
            result["error"] = (
                f"Workflow run #{run_id} 的 headSha (`{run_head_sha[:12]}`) 与本次合并提交 "
                f"`merged_sha` (`{merged_sha[:12]}`) 不一致，已拦截发布。请配置 `sha_input` 或人工核实。"
            )
            raise ReleaseExecutionError(result["error"], result)
        if str(view_data.get("status") or "").lower() == "completed":
            break
        now_after = clock()
        if now_after >= total_deadline:
            result["error"] = (
                f"GitHub Workflow `{workflow}` (run #{run_id}) 轮询超时（超过 {timeout_sec}s 仍未完成）"
                + (f"：{run_url}" if run_url else "")
            )
            raise ReleaseExecutionError(result["error"], result)
        sleep(min(poll_interval_sec, max(0.0, total_deadline - now_after)))

    conclusion = str(view_data.get("conclusion") or "").lower()
    result["conclusion"] = conclusion
    if conclusion != "success":
        log_proc = _run_gh(["gh", "run", "view", str(run_id), "--repo", repo, "--log-failed"], timeout=60)
        raw_log = (log_proc.stdout or "") if log_proc.returncode == 0 else ""
        if not raw_log.strip():
            fb_proc = _run_gh(["gh", "run", "view", str(run_id), "--repo", repo, "--log"], timeout=60)
            raw_log = (fb_proc.stdout or "") if fb_proc.returncode == 0 else (log_proc.stderr or "")
        tail = _tail_lines(raw_log, max_lines=fail_log_lines)
        result["failed_log_tail"] = tail
        result["error"] = (
            f"GitHub Workflow `{workflow}` (run #{run_id}) 执行失败（conclusion={conclusion or 'unknown'}）"
            + (f"：{run_url}" if run_url else "")
            + (f"\n失败日志末尾：\n{tail}" if tail else "")
        )
        raise ReleaseExecutionError(result["error"], result)

    # (e) Post-workflow verification (release_assets & run artifacts)
    verify_cfg = recipe.get("verify") if isinstance(recipe.get("verify"), dict) else {}
    asset_patterns = [str(p).strip() for p in (verify_cfg.get("release_assets") or []) if str(p).strip()]
    artifact_patterns = [str(p).strip() for p in (verify_cfg.get("artifacts") or []) if str(p).strip()]
    verify_report: dict[str, Any] = {
        "passed": True,
        "release_assets": {"expected": asset_patterns, "matched": [], "missing": [], "all_assets": []},
        "artifacts": {"expected": artifact_patterns, "matched": [], "missing": [], "all_artifacts": []},
        "errors": [],
    }
    result["verify"] = verify_report

    if asset_patterns:
        tag_candidates = _resolve_verify_tag_candidates(verify_cfg, recipe, project, merged_sha, params_clean)
        if not tag_candidates:
            verify_report["passed"] = False
            verify_report["errors"].append("无法从参数或 tag_template 推导待核验的 Release tag")
        else:
            rel_data: dict[str, Any] | None = None
            last_rel_err = ""
            for cand_tag in tag_candidates:
                rel_proc = _run_gh([
                    "gh", "release", "view", cand_tag,
                    "--repo", repo,
                    "--json", "tagName,url,isDraft,isPrerelease,assets",
                ])
                if rel_proc.returncode == 0 and (rel_proc.stdout or "").strip():
                    rel_data = json.loads(rel_proc.stdout)
                    result["release_tag"] = str(rel_data.get("tagName") or cand_tag)
                    result["release_url"] = str(rel_data.get("url") or "")
                    break
                last_rel_err = _sanitize_log_text((rel_proc.stderr or rel_proc.stdout or "").strip())[:300]
            if rel_data is None:
                verify_report["passed"] = False
                verify_report["errors"].append(
                    f"未找到 GitHub Release（尝试 tag: {', '.join(tag_candidates)}）：{last_rel_err}"
                )
            else:
                if rel_data.get("isDraft") and not verify_cfg.get("allow_draft", False):
                    verify_report["passed"] = False
                    verify_report["errors"].append(f"Release `{result['release_tag']}` 仍为草稿状态 (isDraft=true)")
                all_assets = [
                    str(a.get("name") or "")
                    for a in (rel_data.get("assets") or [])
                    if isinstance(a, dict) and a.get("name")
                ]
                verify_report["release_assets"]["all_assets"] = all_assets
                matched_assets: list[str] = []
                missing_assets: list[str] = []
                for pat in asset_patterns:
                    hits = [name for name in all_assets if fnmatch.fnmatch(name, pat)]
                    if hits:
                        matched_assets.extend(hits)
                    else:
                        missing_assets.append(pat)
                verify_report["release_assets"]["matched"] = sorted(set(matched_assets))
                verify_report["release_assets"]["missing"] = missing_assets
                if missing_assets:
                    verify_report["passed"] = False
                    verify_report["errors"].append(
                        f"Release `{result['release_tag']}` 缺少预期附件：{', '.join(missing_assets)}"
                        f"（实际附件：{', '.join(all_assets) or '无'}）"
                    )

    if artifact_patterns:
        art_proc = _run_gh(["gh", "api", f"repos/{repo}/actions/runs/{run_id}/artifacts"])
        if art_proc.returncode != 0:
            err = _sanitize_log_text((art_proc.stderr or art_proc.stdout or "").strip())[:300]
            verify_report["passed"] = False
            verify_report["errors"].append(f"查询 workflow run #{run_id} artifacts 失败：{err}")
        else:
            parsed_art = json.loads((art_proc.stdout or "{}").strip() or "{}")
            raw_arts = parsed_art.get("artifacts") if isinstance(parsed_art, dict) else []
            live_arts = [
                str(a.get("name") or "")
                for a in (raw_arts or [])
                if isinstance(a, dict) and a.get("name") and not a.get("expired", False)
            ]
            verify_report["artifacts"]["all_artifacts"] = live_arts
            matched_arts: list[str] = []
            missing_arts: list[str] = []
            for pat in artifact_patterns:
                hits = [name for name in live_arts if fnmatch.fnmatch(name, pat)]
                if hits:
                    matched_arts.extend(hits)
                else:
                    missing_arts.append(pat)
            verify_report["artifacts"]["matched"] = sorted(set(matched_arts))
            verify_report["artifacts"]["missing"] = missing_arts
            if missing_arts:
                verify_report["passed"] = False
                verify_report["errors"].append(
                    f"Workflow run #{run_id} 缺少预期产物：{', '.join(missing_arts)}"
                    f"（实际未过期产物：{', '.join(live_arts) or '无'}）"
                )

    if not verify_report["passed"]:
        result["error"] = "发布产物核验失败：" + "；".join(verify_report["errors"])
        raise ReleaseExecutionError(result["error"], result)

    verify_parts: list[str] = []
    if asset_patterns:
        verify_parts.append(
            f"Release `{result['release_tag']}` 附件核验通过（{len(verify_report['release_assets']['matched'])} 项）"
        )
    if artifact_patterns:
        verify_parts.append(
            f"Run 产物核验通过（{len(verify_report['artifacts']['matched'])} 项）"
        )
    verify_note = ("；" + "，".join(verify_parts)) if verify_parts else ""
    url_part = f" ({run_url})" if run_url else ""
    rel_url_part = f"，Release：{result['release_url']}" if result.get("release_url") else ""
    summary = (
        f"已触发并完成 GitHub Workflow `{workflow}` (run #{run_id}, ref=`{ref}`){url_part}"
        f"{rel_url_part}{verify_note}。"
    )
    result["ok"] = True
    result["summary"] = summary
    return result


def _check_one_http(check: dict, vals: dict) -> str:
    url = _subst(check["url"], vals)
    expect_status = int(check.get("expect_status", 200))
    expect_keys = list(check.get("expect_json_keys") or [])
    expect_contains = str(check.get("expect_contains", ""))
    timeout = int(check.get("timeout_sec", 10))
    retries = max(1, int(check.get("retries", 3)))
    opener = build_opener(ProxyHandler({}))
    last_err = ""
    for attempt in range(retries):
        try:
            req = Request(url, headers=dict(check.get("headers") or {}))
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                body = resp.read().decode("utf-8", errors="replace")
            if status != expect_status:
                raise RuntimeError(f"HTTP {status} != {expect_status}")
            if expect_keys:
                parsed = json.loads(body)
                if not isinstance(parsed, dict):
                    raise RuntimeError(f"expected JSON object with keys {expect_keys}, got {type(parsed).__name__}")
                missing = [k for k in expect_keys if k not in parsed]
                if missing:
                    raise RuntimeError(f"missing JSON keys {missing}")
            if expect_contains and expect_contains not in body:
                raise RuntimeError(f"response missing expected text {expect_contains!r}")
            return f"GET {url} ({status})"
        except Exception as exc:
            last_err = str(exc)
            if attempt + 1 < retries:
                time.sleep(min(5, 1 + attempt))
    raise RuntimeError(f"上线验收失败 ({url}): {last_err}")


def run_post_deploy_checks(
    cfg: AppConfig,
    project: ProjectConfig,
    repo_dir: Path,
    merged_sha: str,
    *,
    deploy_cfg: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> str:
    """Run generic post-deploy live health checks (HTTP assertions and/or shell-free commands)."""
    deploy = dict(project.deploy or {}) if deploy_cfg is None else dict(deploy_cfg or {})
    checks = list(deploy.get("health_checks") or [])
    if not checks:
        return ""
    vals = _template_vals(project, merged_sha, params)
    env = build_subprocess_env(cfg)
    passed: list[str] = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        if check.get("url"):
            passed.append(_check_one_http(check, vals))
        elif check.get("cmd"):
            argv = [_subst(x, vals) for x in check["cmd"]]
            proc = _run_retry(
                argv,
                env=env,
                cwd=repo_dir,
                timeout=int(check.get("timeout_sec", 30)),
                attempts=max(1, int(check.get("retries", 2))),
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()[-400:]
                raise RuntimeError(f"上线验收命令失败 ({' '.join(argv[:4])}): {err}")
            passed.append(" ".join(shlex.quote(x) for x in argv))
    return ("上线实测验收通过: " + "; ".join(passed)) if passed else ""


def schedule_idle_reload(
    cfg: AppConfig,
    project: ProjectConfig,
    *,
    task_id: str,
    root_message_id: str,
    merged_sha: str,
    deploy_cfg: dict[str, Any] | None = None,
    recipe_name: str | None = None,
    params: dict[str, Any] | None = None,
) -> bool:
    """Spawn a detached watcher that waits until no tasks are active, reloads a daemon, then verifies health_checks."""
    deploy = dict(project.deploy or {}) if deploy_cfg is None else dict(deploy_cfg or {})
    if deploy_cfg is not None and str(deploy.get("type", "none")) == "none":
        return False
    reload_cmd = deploy.get("reload_when_idle_cmd")
    if not isinstance(reload_cmd, list) or not reload_cmd:
        return False
    vals = _template_vals(project, merged_sha, params)
    argv = [_subst(x, vals) for x in reload_cmd]
    delay_sec = max(0, int(deploy.get("reload_delay_sec", 3)))
    max_wait_sec = max(0, int(deploy.get("reload_max_wait_sec", 1800)))
    config_path = str(cfg.config_path or (cfg.data_dir / "config.yaml"))
    selected_recipe = str(recipe_name or "")
    helper = (
        "import json, sqlite3, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "cfg_path, pid, task_id, root_mid, sha, delay_s, max_wait_s, cmd_json, rname = sys.argv[1:10]\n"
        "if int(delay_s) > 0:\n"
        "    time.sleep(int(delay_s))\n"
        "from devflow.config import load_config\n"
        "from devflow.deploy import run_post_deploy_checks\n"
        "from devflow.feishu import Notifier\n"
        "cfg = load_config(cfg_path)\n"
        "deadline = time.monotonic() + int(max_wait_s)\n"
        "became_idle = False\n"
        "while True:\n"
        "    try:\n"
        "        con = sqlite3.connect(cfg.db_path, timeout=10.0)\n"
        "        cnt = con.execute(\"SELECT COUNT(*) FROM tasks WHERE status IN ('QUEUED','PLANNING','DEVELOPING','AUDITING','RELEASING')\").fetchone()[0]\n"
        "        con.close()\n"
        "        if cnt == 0:\n"
        "            became_idle = True\n"
        "            break\n"
        "    except Exception:\n"
        "        pass\n"
        "    if time.monotonic() >= deadline:\n"
        "        break\n"
        "    time.sleep(min(2, max(0.1, deadline - time.monotonic())))\n"
        "notifier = Notifier(cfg.feishu, enabled=True)\n"
        "if not became_idle:\n"
        "    try:\n"
        "        notifier.post(role='release', parent_message_id=root_mid, text=f'⏭ `{task_id}` 等待空闲超过 {max_wait_s}s 仍有活跃任务运行，已跳过自动重载以避免中断进行中的任务，请待空闲后手动重载。', dedup_key=f'reload-skip-{sha[:8]}')\n"
        "    except Exception:\n"
        "        pass\n"
        "    raise SystemExit(0)\n"
        "cmd = json.loads(cmd_json)\n"
        "proc = subprocess.run(cmd, text=True, capture_output=True, timeout=60)\n"
        "time.sleep(4)\n"
        "proj = cfg.projects.get(pid)\n"
        "if proc.returncode != 0:\n"
        "    err = (proc.stderr or proc.stdout or '').strip()[-400:]\n"
        "    notifier.post(role='release', parent_message_id=root_mid, text=f'❌ `{task_id}` 空闲自动重载失败：{err}', dedup_key=f'reload-fail-{sha[:8]}', mention_owner=True)\n"
        "    raise SystemExit(1)\n"
        "target_cfg = None\n"
        "if proj:\n"
        "    if rname:\n"
        "        target_cfg = ((proj.release or {}).get('recipes') or {}).get(rname)\n"
        "    if target_cfg is None:\n"
        "        target_cfg = proj.deploy or {}\n"
        "if proj and isinstance(target_cfg, dict) and target_cfg.get('health_checks'):\n"
        "    try:\n"
        "        summary = run_post_deploy_checks(cfg, proj, cfg.repos_dir / pid, sha, deploy_cfg=target_cfg)\n"
        "        if summary:\n"
        "            notifier.post(role='release', parent_message_id=root_mid, text=f'✅ `{task_id}` 重载完成，{summary}', dedup_key=f'reload-ok-{sha[:8]}', verbose_only=True)\n"
        "    except Exception as exc:\n"
        "        notifier.post(role='release', parent_message_id=root_mid, text=f'❌ `{task_id}` 重载后上线验收失败：{exc}', dedup_key=f'verify-fail-{sha[:8]}', mention_owner=True)\n"
        "        raise SystemExit(1)\n"
    )
    env = build_subprocess_env(cfg)
    pkg_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root
    subprocess.Popen(
        [
            sys.executable,
            "-c",
            helper,
            config_path,
            project.id,
            task_id,
            root_message_id,
            merged_sha,
            str(delay_sec),
            str(max_wait_sec),
            json.dumps(argv),
            selected_recipe,
        ],
        env=env,
        cwd=str(cfg.data_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def run_post_merge_deploy(
    cfg: AppConfig,
    project: ProjectConfig,
    repo_dir: Path,
    merged_sha: str,
    *,
    recipe: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> str:
    deploy = dict(project.deploy or {}) if recipe is None else dict(recipe or {})
    dtype = deploy.get("type", "none")
    explicit_recipe = recipe is not None
    if dtype == "none":
        summary = f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，无需额外远端部署。"
        if explicit_recipe:
            return summary
    elif dtype == "rayctl_ssh":
        mapped = {
            **deploy,
            "type": "ssh_artifact",
            "build_cmd": ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", "{output}", "."],
            "build_env": {
                "GOOS": deploy.get("goos", "linux"),
                "GOARCH": deploy.get("goarch", "arm64"),
                "CGO_ENABLED": "0",
            },
            "artifact_name": Path(str(deploy.get("remote_bin", "rayctl"))).name,
            "smoke_cmd": "{remote_bin} --help >/dev/null",
        }
        summary = _deploy_ssh_artifact(cfg, mapped, repo_dir, merged_sha, project, params=params)
    elif dtype == "command":
        summary = _deploy_command(cfg, deploy, repo_dir, merged_sha, project, params=params)
    elif dtype == "ssh_artifact":
        summary = _deploy_ssh_artifact(cfg, deploy, repo_dir, merged_sha, project, params=params)
    elif dtype == "github_workflow":
        res = run_github_workflow_release(cfg, project, deploy, merged_sha, params=params)
        summary = str(res.get("summary") or "")
    else:
        raise ValueError(f"Unsupported deploy type: {dtype}")

    # Run synchronous post-deploy health checks unless deferred until after an idle daemon reload
    if deploy.get("health_checks") and not deploy.get("reload_when_idle_cmd"):
        verify_summary = run_post_deploy_checks(
            cfg,
            project,
            repo_dir,
            merged_sha,
            deploy_cfg=deploy,
            params=params,
        )
        if verify_summary:
            summary = f"{summary} {verify_summary}"
    elif deploy.get("reload_when_idle_cmd"):
        summary = f"{summary}（已排程空闲自动重载并执行上线验收）"
    return summary
