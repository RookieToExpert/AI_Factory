"""DevFlow CLI entrypoint: serve, doctor, init-repos, status, run."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

from . import dns_fallback
from .config import load_config
from .feishu import IncomingMessage, Notifier, run_supervisor_ws
from .git_ops import ensure_clean_mirror, verify_project_baseline
from .github_issues import IssueSyncRunner
from .pipeline import Orchestrator
from .runners import build_subprocess_env
from .store import TaskStore
from .scheduler import ScheduleRunner
from .web import start_web_server
from .project_admin import probe_github_repo, save_project
from .release import get_project_release_config
from .export_static import DEFAULT_TASK_LIMIT, run_export_cli


def _setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / "devflow.log", encoding="utf-8"),
        ],
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    dns_fallback.install()
    cfg = load_config(args.config)
    env = build_subprocess_env(cfg)

    print("=== 1. CLI Binaries ===")
    for binary in ("agy", "codex", "claude", "gh", "git", "go", "swift", "python3"):
        found = shutil.which(binary, path=env["PATH"])
        print(f"  {binary:8s}: {found or 'NOT FOUND'}")

    print("\n=== 2. Feishu Bot Credentials ===")
    notifier = Notifier(cfg.feishu, enabled=True)
    for role, status in notifier.check_credentials().items():
        print(f"  {role:10s} ({cfg.feishu.bots[role].name}): {status}")

    print("\n=== 3. GitHub CLI Auth ===")
    gh = subprocess.run(["gh", "auth", "status"], env=env, text=True, capture_output=True, timeout=20)
    print("  " + (gh.stdout or gh.stderr).strip().replace("\n", "\n  "))

    legacy_ssh_type = "ray" + "ctl_ssh"
    ssh_targets: list[tuple[str, dict]] = []
    for p in cfg.projects.values():
        rel_cfg = get_project_release_config(p)
        for rname, recipe in rel_cfg.recipes.items():
            if recipe.type in {"ssh_artifact", legacy_ssh_type} and recipe.raw.get("ssh_host"):
                label = p.id if rel_cfg.is_legacy else f"{p.id}/{rname}"
                ssh_targets.append((label, recipe.raw))
    if ssh_targets:
        print("\n=== 4. SSH Deploy Targets ===")
        for target_label, deploy in ssh_targets:
            ssh = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-p", str(deploy.get("ssh_port", 22)), str(deploy["ssh_host"]), "hostname && uname -m && sudo -n true && echo SUDO_OK"], env=env, text=True, capture_output=True, timeout=15)
            print(f"  {target_label}: " + (("OK: " if ssh.returncode == 0 else "ERROR: ") + (ssh.stdout if ssh.returncode == 0 else (ssh.stderr or ssh.stdout)).strip()))
    else:
        print("\n=== 4. SSH Deploy Targets ===\n  No SSH deploy targets configured.")

    print("\n=== 5. Clean Repo Mirrors ===")
    for pid in cfg.projects:
        repo_dir = cfg.repos_dir / pid
        print(f"  {pid:18s}: {'READY' if (repo_dir / '.git').exists() else 'NOT INITIALIZED (run init-repos)'}")
    if getattr(args, "check_tests", False):
        print("\n=== 6. Baseline Project Tests ===")
        failed = False
        for pid, project in cfg.projects.items():
            try:
                report = verify_project_baseline(cfg, project)
                print(f"  {pid:18s}: {report.summary}")
                if not report.passed:
                    failed = True
                    if report.output:
                        print(f"    {report.output[-4000:]}")
            except Exception as exc:
                failed = True
                print(f"  {pid:18s}: ❌ {exc}")
        return 1 if failed else 0
    return 0


def cmd_init_repos(args: argparse.Namespace) -> int:
    dns_fallback.install()
    cfg = load_config(args.config)
    for pid, proj in cfg.projects.items():
        print(f"Syncing {pid} ({proj.repository})...", flush=True)
        path = ensure_clean_mirror(cfg, proj)
        print(f"  -> {path}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = TaskStore(cfg.db_path)
    tasks = store.list_tasks(limit=args.limit)
    if not tasks:
        print("No tasks yet.")
        return 0
    for t in tasks:
        print(f"{t.id}  {t.status:12s}  {t.project_id or '-':16s}  rework={t.rework_count}  {t.request_text[:60]}")
        if t.pr_url:
            print(f"    PR: {t.pr_url}")
        if t.status == "NEEDS_USER" and t.last_question:
            print(f"    Q:  {t.last_question[:120]}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    dns_fallback.install()
    cfg = load_config(args.config)
    _setup_logging(cfg.logs_dir)
    store = TaskStore(cfg.db_path)
    notifier = Notifier(cfg.feishu, enabled=True)

    # Hard safety: never silently auto-retry tasks interrupted by crash/reboot
    recovered = store.recover_interrupted_on_boot()
    for t in recovered:
        if t.status == "RELEASE_FAILED":
            text = (
                f"⏸ 服务刚重启，`{t.id}` 在合并后发布阶段中断（状态已标记为 `RELEASE_FAILED`）。"
                "请先核实远端是否已触发发布，再决定是否回复 `release` 重试。"
            )
        else:
            proj = cfg.projects.get(t.project_id or "") if t.project_id else None
            holds_slot = (
                t.status == "NEEDS_USER"
                and str(t.paused_stage or "").upper() in {"DEVELOPING", "AUDITING", "RELEASING"}
                and not (t.merged_sha and str(t.merged_sha).strip())
                and proj is not None
                and int(getattr(proj, "max_dev_concurrency", 0) or 0) > 0
            )
            slot_suffix = "（暂停中仍占用项目开发并发槽位，回复 `retry` 继续或 `cancel` 释放槽位）" if holds_slot else ""
            text = f"⏸ 服务刚重启，`{t.id}` 在 `{t.paused_stage}` 阶段中断，已暂停。回复 `retry` 继续或 `cancel` 终止。{slot_suffix}"
        notifier.post(
            role="supervisor",
            parent_message_id=t.root_message_id,
            text=text,
            dedup_key=f"boot-recover-{t.id}-{t.updated_at}",
            mention_owner=True,
        )

    orch = Orchestrator(cfg=cfg, store=store, notifier=notifier)
    # Drain persisted dev-queued tasks AFTER recover_interrupted_on_boot so paused in-flight tasks hold their slots.
    orch.recover_queued_dev_tasks()
    scheduler = ScheduleRunner(orch).start()
    issue_syncer = IssueSyncRunner(orch).start()
    if cfg.web.enabled:
        handle = start_web_server(orch, scheduler, issue_syncer=issue_syncer)
        logging.getLogger("devflow.web").info("Web console listening at %s", handle.url)
    run_supervisor_ws(cfg.feishu, orch.handle_incoming, attachments_dir=cfg.attachments_dir)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    dns_fallback.install()
    cfg = load_config(args.config)
    if args.host or args.port:
        from dataclasses import replace
        cfg = replace(cfg, web=replace(cfg.web, host=args.host or cfg.web.host, port=args.port or cfg.web.port))
    _setup_logging(cfg.logs_dir)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False))
    orch.recover_queued_dev_tasks()
    scheduler = ScheduleRunner(orch).start()
    issue_syncer = IssueSyncRunner(orch).start()
    handle = start_web_server(orch, scheduler, issue_syncer=issue_syncer)
    print(handle.url, flush=True)
    try:
        handle.thread.join()
    except KeyboardInterrupt:
        issue_syncer.stop()
        handle.stop()
    return 0


def cmd_web_token(args: argparse.Namespace) -> int:
    import os
    import secrets

    cfg = load_config(args.config)
    path = cfg.web_token_path
    if args.rotate and path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    os.chmod(path, 0o600)
    print(path.read_text(encoding="utf-8").strip())
    return 0


def cmd_add_project(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    item = probe_github_repo(cfg, args.repo)
    saved = save_project(cfg.config_path or Path(args.config).expanduser(), item.pop("id"), item)
    print(saved)
    return 0


def cmd_export_static(args: argparse.Namespace) -> int:
    return run_export_cli(
        config_path=args.config,
        out_dir=args.out,
        limit=args.limit,
        empty=bool(args.empty),
    )


def cmd_run(args: argparse.Namespace) -> int:
    """Interactive local CLI run (stdout notifier, no Feishu needed for testing)."""
    dns_fallback.install()
    cfg = load_config(args.config)
    _setup_logging(cfg.logs_dir)
    store = TaskStore(cfg.db_path)
    notifier = Notifier(cfg.feishu, enabled=False)
    orch = Orchestrator(cfg=cfg, store=store, notifier=notifier)

    root_id = f"cli-{uuid.uuid4().hex[:10]}"
    orch.handle_incoming(
        IncomingMessage(
            message_id=root_id,
            chat_id="cli-local",
            root_id=None,
            parent_id=None,
            thread_id=root_id,
            sender_open_id=cfg.feishu.owner_open_id,
            text=args.request,
            mentioned_bot=True,
        )
    )
    task = store.find_by_thread_or_root(thread_id=root_id, root_id=root_id, parent_id=None)
    if not task:
        return 1
    while task.status in ("AWAITING_GO", "AWAITING_RELEASE", "NEEDS_USER"):
        reply = input(f"\n[{task.id} | {task.status}] 输入回复 (go / release / 修改意见 / cancel): ").strip()
        if not reply:
            continue
        orch.handle_incoming(
            IncomingMessage(
                message_id=f"cli-{uuid.uuid4().hex[:10]}",
                chat_id="cli-local",
                root_id=root_id,
                parent_id=root_id,
                thread_id=root_id,
                sender_open_id=cfg.feishu.owner_open_id,
                text=reply,
                mentioned_bot=True,
            )
        )
        task = store.get_task(task.id)
        assert task is not None
    print(f"\nFinal status: {task.id} -> {task.status}")
    return 0 if task.status == "DONE" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="devflow", description="Lightweight Multi-CLI Dev Orchestrator")
    parser.add_argument("--config", default="~/dev/devflow/config.yaml", help="Path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run Feishu WebSocket daemon (supervisor entry + 4-bot thread reporter)")
    p_web = sub.add_parser("web", help="Run LAN Web Console")
    p_web.add_argument("--host", default=None)
    p_web.add_argument("--port", type=int, default=None)
    p_token = sub.add_parser("web-token", help="Print or rotate LAN access token")
    p_token.add_argument("--rotate", action="store_true")
    p_add = sub.add_parser("add-project", help="Probe and add a GitHub project")
    p_add.add_argument("repo")
    p_doctor = sub.add_parser("doctor", help="Verify CLIs, Feishu bots, GitHub auth, SSH, and repo mirrors")
    p_doctor.add_argument("--check-tests", action="store_true", help="Run baseline bootstrap and project tests")
    sub.add_parser("init-repos", help="Clone or refresh clean Git mirrors for all configured projects")

    p_status = sub.add_parser("status", help="Show recent tasks")
    p_status.add_argument("-n", "--limit", type=int, default=10)

    p_run = sub.add_parser("run", help="Run one task interactively in local terminal (no Feishu)")
    p_run.add_argument("request", help="Requirement text")

    p_export = sub.add_parser("export-static", help="Export read-only static snapshot for Pages deployment")
    p_export.add_argument("--out", required=True, help="Output directory for static snapshot")
    p_export.add_argument("--limit", type=int, default=DEFAULT_TASK_LIMIT, help="Max tasks to export (default: 200)")
    p_export.add_argument("--empty", action="store_true", help="Export an empty placeholder snapshot with no tasks")

    args = parser.parse_args(argv)
    return {
        "serve": cmd_serve,
        "web": cmd_web,
        "web-token": cmd_web_token,
        "add-project": cmd_add_project,
        "doctor": cmd_doctor,
        "init-repos": cmd_init_repos,
        "status": cmd_status,
        "run": cmd_run,
        "export-static": cmd_export_static,
    }[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
