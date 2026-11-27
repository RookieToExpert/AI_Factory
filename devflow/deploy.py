"""Generic post-merge deployment drivers."""
from __future__ import annotations
import hashlib
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env

DEPLOY_DRIVERS = {"none", "command", "ssh_artifact", "rayctl_ssh"}

def _run_retry(argv, *, env, timeout, attempts=1, cwd=None):
    last = None
    for i in range(max(1, attempts)):
        last = subprocess.run(argv, env=env, cwd=str(cwd) if cwd else None, text=True, capture_output=True, timeout=timeout, shell=False)
        if last.returncode == 0: return last
        if i + 1 < attempts: time.sleep(min(15, 3 * (i + 1)))
    return last

def _subst(value, vals): return str(value).format(**vals)

def _deploy_command(cfg, deploy, repo_dir, sha, project):
    vals = {"sha": sha, "short_sha": sha[:8], "branch": project.default_branch, "project_id": project.id}
    env = build_subprocess_env(cfg); env.update({str(k): _subst(v, vals) for k, v in (deploy.get("env") or {}).items()})
    summaries = []
    for command in deploy.get("commands", []):
        argv = [_subst(x, vals) for x in command]
        proc = _run_retry(argv, env=env, cwd=repo_dir, timeout=int(deploy.get("timeout_sec", 300)), attempts=int(deploy.get("retry_attempts", 1)))
        if proc.returncode != 0: raise RuntimeError(f"deploy command failed: {argv[0]}")
        summaries.append(" ".join(shlex.quote(x) for x in argv))
    return f"已合入 `{project.default_branch}` (`{sha[:8]}`)，执行部署步骤: " + "; ".join(summaries)

def _deploy_ssh_artifact(cfg, deploy, repo_dir, merged_sha, project=None):
    project_id = project.id if project else "project"; env = build_subprocess_env(cfg); remote_bin = str(deploy["remote_bin"]); short = merged_sha[:8]
    with tempfile.TemporaryDirectory(prefix="devflow-build-") as tmp:
        local_bin = Path(tmp) / str(deploy.get("artifact_name") or Path(remote_bin).name)
        vals = {"output": str(local_bin), "sha": merged_sha, "short_sha": short}
        build_cmd = [_subst(x, vals) for x in deploy.get("build_cmd", ["go", "build", "-o", "{output}", "."])]
        build_env = dict(env); build_env.update({str(k): _subst(v, vals) for k, v in (deploy.get("build_env") or {}).items()})
        proc = subprocess.run(build_cmd, cwd=str(repo_dir), env=build_env, text=True, capture_output=True, timeout=int(deploy.get("build_timeout_sec", 300)), shell=False)
        if proc.returncode != 0: raise RuntimeError(f"artifact build failed: {(proc.stderr or proc.stdout)[-500:]}")
        local_hash = hashlib.sha256(local_bin.read_bytes()).hexdigest(); host, port = str(deploy["ssh_host"]), str(deploy.get("ssh_port", 22)); remote_tmp = f"/tmp/{project_id}-{short}.new"
        scp = _run_retry(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-P", port, str(local_bin), f"{host}:{remote_tmp}"], env=env, timeout=120, attempts=int(deploy.get("retry_attempts", 8)))
        if scp.returncode != 0: raise RuntimeError("artifact upload failed")
        smoke = str(deploy.get("smoke_cmd", "")).format(remote_bin=remote_bin, sha=merged_sha, short_sha=short); remote_staging = f"{remote_bin}.staging.{short}"
        cmd = f"set -e; sudo cp {shlex.quote(remote_tmp)} {shlex.quote(remote_staging)}; sudo chmod 0755 {shlex.quote(remote_staging)}; sudo mv -f {shlex.quote(remote_staging)} {shlex.quote(remote_bin)}; rm -f {shlex.quote(remote_tmp)}; sha256sum {shlex.quote(remote_bin)} | awk '{{print $1}}'" + (f"; {smoke}" if smoke else "")
        ssh = _run_retry(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-p", port, host, cmd], env=env, timeout=120, attempts=int(deploy.get("retry_attempts", 8)))
        if ssh.returncode != 0: raise RuntimeError("remote install or smoke test failed")
        remote_hash = next((x.strip() for x in (ssh.stdout or "").splitlines() if len(x.strip()) == 64), "")
        if remote_hash and remote_hash != local_hash: raise RuntimeError(f"SHA256 mismatch: local={local_hash} remote={remote_hash}")
    return f"已合入 `{project.default_branch if project else 'main'}` (`{short}`) 并部署 `{remote_bin}` (sha256=`{local_hash[:12]}`)。"

def run_post_merge_deploy(cfg: AppConfig, project: ProjectConfig, repo_dir: Path, merged_sha: str) -> str:
    deploy = dict(project.deploy or {}); dtype = deploy.get("type", "none")
    if dtype == "none": return f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，无需额外远端部署。"
    if dtype == "rayctl_ssh":
        deploy = {**deploy, "type": "ssh_artifact", "build_cmd": ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", "{output}", "."], "build_env": {"GOOS": deploy.get("goos", "linux"), "GOARCH": deploy.get("goarch", "arm64"), "CGO_ENABLED": "0"}, "artifact_name": Path(str(deploy.get("remote_bin", "rayctl"))).name, "smoke_cmd": "{remote_bin} --help >/dev/null"}
    if dtype == "command": return _deploy_command(cfg, deploy, repo_dir, merged_sha, project)
    if deploy.get("type") == "ssh_artifact": return _deploy_ssh_artifact(cfg, deploy, repo_dir, merged_sha, project)
    raise ValueError(f"Unsupported deploy type: {dtype}")
