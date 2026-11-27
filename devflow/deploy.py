"""Post-merge deployment hooks (rayctl cross-compile + atomic SSH install)."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile
import time

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env


def _run_retry(argv: list[str], *, env: dict[str, str], timeout: int, attempts: int = 8) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    for i in range(attempts):
        proc = subprocess.run(argv, env=env, text=True, capture_output=True, timeout=timeout)
        if proc.returncode == 0:
            return proc
        last = proc
        if i + 1 < attempts:
            time.sleep(min(15, 3 * (i + 1)))
    assert last is not None
    return last


def run_post_merge_deploy(
    cfg: AppConfig,
    project: ProjectConfig,
    repo_dir: Path,
    merged_sha: str,
) -> str:
    deploy = project.deploy or {}
    dtype = deploy.get("type", "none")
    if dtype == "none":
        return f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，无需额外远端部署。"
    if dtype == "rayctl_ssh":
        return _deploy_rayctl_ssh(cfg, deploy, repo_dir, merged_sha)
    raise ValueError(f"Unsupported deploy type: {dtype}")


def _deploy_rayctl_ssh(
    cfg: AppConfig,
    deploy: dict,
    repo_dir: Path,
    merged_sha: str,
) -> str:
    ssh_host = str(deploy["ssh_host"])
    ssh_port = str(deploy.get("ssh_port", 22))
    remote_bin = str(deploy.get("remote_bin", "/usr/local/bin/rayctl"))
    goos = str(deploy.get("goos", "linux"))
    goarch = str(deploy.get("goarch", "arm64"))

    env = build_subprocess_env(cfg)
    build_env = dict(env, GOOS=goos, GOARCH=goarch, CGO_ENABLED="0")

    with tempfile.TemporaryDirectory(prefix="devflow-rayctl-build-") as tmp:
        local_bin = Path(tmp) / "rayctl"
        proc = subprocess.run(
            ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(local_bin), "."],
            cwd=str(repo_dir),
            env=build_env,
            text=True,
            capture_output=True,
            timeout=180,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"rayctl 交叉编译失败: {(proc.stderr or proc.stdout)[-500:]}")

        local_sha256 = hashlib.sha256(local_bin.read_bytes()).hexdigest()
        remote_tmp = f"/tmp/rayctl-{merged_sha[:8]}.new"

        scp_proc = _run_retry(
            ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-P", ssh_port,
             str(local_bin), f"{ssh_host}:{remote_tmp}"],
            env=env,
            timeout=120,
        )
        if scp_proc.returncode != 0:
            raise RuntimeError(f"rayctl scp 上传开发机失败: {(scp_proc.stderr or scp_proc.stdout)[-400:]}")

        remote_staging = f"{remote_bin}.staging.{merged_sha[:8]}"
        remote_cmd = (
            f"set -e; "
            f"sudo cp {remote_tmp} {remote_staging} && "
            f"sudo chmod 0755 {remote_staging} && "
            f"sudo mv -f {remote_staging} {remote_bin} && "
            f"rm -f {remote_tmp} && "
            f"sha256sum {remote_bin} | awk '{{print $1}}' && "
            f"command -v rayctl && "
            f"rayctl --help >/dev/null"
        )
        ssh_proc = _run_retry(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-p", ssh_port, ssh_host, remote_cmd],
            env=env,
            timeout=90,
        )
        if ssh_proc.returncode != 0:
            raise RuntimeError(f"rayctl 远端原子替换/冒烟失败: {(ssh_proc.stderr or ssh_proc.stdout)[-400:]}")

        lines = [line.strip() for line in ssh_proc.stdout.splitlines() if line.strip()]
        remote_sha256 = lines[0] if lines else ""
        if remote_sha256 != local_sha256:
            raise RuntimeError(f"rayctl SHA256 校验不一致: local={local_sha256[:12]} remote={remote_sha256[:12]}")

    return (
        f"已合入 `main` (`{merged_sha[:8]}`) 并同步到开发机 `{remote_bin}` "
        f"({goos}/{goarch}, sha256=`{local_sha256[:12]}`, `rayctl --help` 冒烟通过)。"
    )
