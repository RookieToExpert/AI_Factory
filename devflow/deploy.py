"""Generic post-merge deployment drivers and post-deploy live verification."""
from __future__ import annotations
import hashlib
import json
import logging
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, Request, build_opener

from .config import AppConfig, ProjectConfig
from .runners import build_subprocess_env

log = logging.getLogger("devflow.deploy")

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


def run_post_deploy_checks(cfg: AppConfig, project: ProjectConfig, repo_dir: Path, merged_sha: str) -> str:
    """Run generic post-deploy live health checks (HTTP assertions and/or shell-free commands)."""
    deploy = dict(project.deploy or {})
    checks = list(deploy.get("health_checks") or [])
    if not checks:
        return ""
    vals = {"sha": merged_sha, "short_sha": merged_sha[:8], "branch": project.default_branch, "project_id": project.id}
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
) -> bool:
    """Spawn a detached watcher that waits until no tasks are active, reloads a daemon, then verifies health_checks."""
    deploy = dict(project.deploy or {})
    reload_cmd = deploy.get("reload_when_idle_cmd")
    if not isinstance(reload_cmd, list) or not reload_cmd:
        return False
    vals = {"sha": merged_sha, "short_sha": merged_sha[:8], "branch": project.default_branch, "project_id": project.id}
    argv = [_subst(x, vals) for x in reload_cmd]
    delay_sec = max(0, int(deploy.get("reload_delay_sec", 3)))
    max_wait_sec = max(0, int(deploy.get("reload_max_wait_sec", 1800)))
    config_path = str(cfg.config_path or (cfg.data_dir / "config.yaml"))
    helper = (
        "import json, sqlite3, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "cfg_path, pid, task_id, root_mid, sha, delay_s, max_wait_s, cmd_json = sys.argv[1:9]\n"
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
        "if proj and (proj.deploy or {}).get('health_checks'):\n"
        "    try:\n"
        "        summary = run_post_deploy_checks(cfg, proj, cfg.repos_dir / pid, sha)\n"
        "        if summary:\n"
        "            notifier.post(role='release', parent_message_id=root_mid, text=f'✅ `{task_id}` 重载完成，{summary}', dedup_key=f'reload-ok-{sha[:8]}')\n"
        "    except Exception as exc:\n"
        "        notifier.post(role='release', parent_message_id=root_mid, text=f'❌ `{task_id}` 重载后上线验收失败：{exc}', dedup_key=f'verify-fail-{sha[:8]}', mention_owner=True)\n"
        "        raise SystemExit(1)\n"
    )
    env = build_subprocess_env(cfg)
    pkg_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root
    subprocess.Popen(
        [sys.executable, "-c", helper, config_path, project.id, task_id, root_message_id, merged_sha, str(delay_sec), str(max_wait_sec), json.dumps(argv)],
        env=env,
        cwd=str(cfg.data_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def run_post_merge_deploy(cfg: AppConfig, project: ProjectConfig, repo_dir: Path, merged_sha: str) -> str:
    deploy = dict(project.deploy or {}); dtype = deploy.get("type", "none")
    if dtype == "none":
        summary = f"已合入 `{project.default_branch}` (`{merged_sha[:8]}`)，无需额外远端部署。"
    elif dtype == "rayctl_ssh":
        mapped = {**deploy, "type": "ssh_artifact", "build_cmd": ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", "{output}", "."], "build_env": {"GOOS": deploy.get("goos", "linux"), "GOARCH": deploy.get("goarch", "arm64"), "CGO_ENABLED": "0"}, "artifact_name": Path(str(deploy.get("remote_bin", "rayctl"))).name, "smoke_cmd": "{remote_bin} --help >/dev/null"}
        summary = _deploy_ssh_artifact(cfg, mapped, repo_dir, merged_sha, project)
    elif dtype == "command":
        summary = _deploy_command(cfg, deploy, repo_dir, merged_sha, project)
    elif dtype == "ssh_artifact":
        summary = _deploy_ssh_artifact(cfg, deploy, repo_dir, merged_sha, project)
    else:
        raise ValueError(f"Unsupported deploy type: {dtype}")

    # Run synchronous post-deploy health checks unless deferred until after an idle daemon reload
    if deploy.get("health_checks") and not deploy.get("reload_when_idle_cmd"):
        verify_summary = run_post_deploy_checks(cfg, project, repo_dir, merged_sha)
        if verify_summary:
            summary = f"{summary} {verify_summary}"
    elif deploy.get("reload_when_idle_cmd"):
        summary = f"{summary}（已排程空闲自动重载并执行上线验收）"
    return summary
