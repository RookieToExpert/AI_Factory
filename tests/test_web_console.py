"""End-to-end tests for DevFlow LAN Web Console, 3-layer memory, scheduler, and hot-reload."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import yaml

from devflow.config import (
    AppConfig,
    BotConfig,
    FeishuConfig,
    PipelineConfig,
    ProjectConfig,
    ProxyConfig,
    RoleConfig,
    WebConfig,
)
from devflow.feishu import Notifier
from devflow.memory import MemoryStore
from devflow.pipeline import Orchestrator
from devflow.prompts import build_plan_prompt
from devflow.runners import ProcessRegistry, RunResult
from devflow.scheduler import ScheduleRunner, cron_matches, validate_cron
from devflow.store import TaskStore
from devflow.web import _token, start_web_server


class _DummyRunner:
    def __init__(self) -> None:
        self.cfg = None

    def run_structured(self, *, role_cfg, **kwargs):
        return RunResult(
            data={"status": "ok", "summary": "巡检正常", "title": "巡检", "project_id": "rayctl",
                  "architecture_notes": "", "files_to_change": [], "implementation_steps": [],
                  "acceptance_criteria": [], "risks": [], "question": ""},
            raw_output="{}",
            duration_sec=0.1,
            cli=role_cfg.cli,
            model=role_cfg.model,
            effort=role_cfg.effort,
            session_id="sess-test",
        )


def _write_temp_config(
    tmp_path: Path,
    *,
    require_auth_local: bool = False,
    public_url: str = "",
    allowed_origins: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
) -> tuple[Path, AppConfig]:
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir(parents=True, exist_ok=True)
    for role in ("supervisor", "dev", "audit", "release"):
        (bots_dir / f"{role}.env").write_text(
            f"FEISHU_APP_ID=cli_{role}_id\nFEISHU_APP_SECRET=SUPER_SECRET_{role.upper()}_VALUE\n",
            encoding="utf-8",
        )
    cfg_path = tmp_path / "config.yaml"
    raw = {
        "data_dir": str(tmp_path),
        "env_path": "/usr/bin:/bin",
        "proxy": {},
        "web": {
            "enabled": True,
            "host": "127.0.0.1",
            "port": 0,
            "auth_token_file": str(bots_dir / "web_token"),
            "require_auth_local": require_auth_local,
            "public_url": public_url,
            "allowed_origins": allowed_origins or [],
            "allowed_hosts": allowed_hosts or [],
        },
        "feishu": {
            "chat_id": "oc_test",
            "owner_open_id": "ou_test",
            "require_mention": True,
            "bots": {
                r: {"name": r, "env_file": str(bots_dir / f"{r}.env")}
                for r in ("supervisor", "dev", "audit", "release")
            },
        },
        "roles": {
            "supervisor": {"cli": "agy", "model": "claude-opus-5-5-high", "effort": "high", "timeout_sec": 60, "idle_timeout_sec": 30, "heartbeat_sec": 30},
            "dev": {"cli": "codex", "model": "gpt-6.2-astra", "effort": "high", "timeout_sec": 60, "idle_timeout_sec": 30, "heartbeat_sec": 30},
            "audit": {"cli": "codex", "model": "gpt-6.2-sol", "effort": "high", "timeout_sec": 60, "idle_timeout_sec": 30, "heartbeat_sec": 30},
            "release": {"cli": "codex", "model": "gpt-6.1-terra", "effort": "low", "timeout_sec": 60, "idle_timeout_sec": 30, "heartbeat_sec": 30},
        },
        "effort_presets": {},
        "pipeline": {"require_plan_approval": True, "max_rework": 2, "merge_method": "squash"},
        "projects": {
            "rayctl": {
                "label": "rayctl",
                "aliases": ["rayctl"],
                "repository": "RookieToExpert/rayctl",
                "default_branch": "main",
                "stack": "Go",
                "description": "CLI tool",
                "test_commands": [["go", "test", "./..."]],
                "deploy": {"type": "none"},
            }
        },
    }
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    from devflow.config import load_config
    return cfg_path, load_config(cfg_path)


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8")), dict(exc.headers)


def test_memory_store_atomic_and_prompt_injection(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory", tmp_path / "repos")
    store.write("global", None, "全局禁止泄露密钥")
    store.write("project", "rayctl", "rayctl 使用 Go 1.26")
    store.write("role", "supervisor", "先列选项再出详案")
    composed = store.compose_for("supervisor", "rayctl")
    assert "全局禁止泄露密钥" in composed
    assert "rayctl 使用 Go 1.26" in composed
    assert "先列选项再出详案" in composed

    _, cfg = _write_temp_config(tmp_path)
    prompt = build_plan_prompt(cfg, "优化节点列表", "rayctl", [], memory_context=composed)
    assert "团队长期记忆与规范" in prompt
    assert "全局禁止泄露密钥" in prompt

    try:
        store.read("project", "../secret")
    except ValueError:
        pass
    else:
        raise AssertionError("path traversal accepted")


def test_cron_matcher_and_validation():
    dt = datetime(2026, 11, 27, 10, 15)
    assert cron_matches("*/15 * * * *", dt)
    assert cron_matches("15 9-17 * * *", dt)
    assert cron_matches("15 10 * * 1-5", dt)
    assert not cron_matches("0 10 * * *", dt)
    try:
        validate_cron("*/0 * * * *")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid cron accepted")


def test_web_console_lan_auth_and_secret_safety(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path, require_auth_local=True)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        # 1. Unauthenticated access must return 401
        code, _, _ = _http_json(f"{base}/api/overview")
        assert code == 401

        # 2. Wrong token rejected
        code, _, _ = _http_json(f"{base}/api/auth/login", method="POST", body={"token": "wrong-token"})
        assert code == 401

        # 3. Valid token sets HttpOnly cookie and grants access
        tok = _token(cfg)
        code, body, hdrs = _http_json(f"{base}/api/auth/login", method="POST", body={"token": tok})
        assert code == 200 and body["authenticated"] is True
        set_cookie = hdrs.get("Set-Cookie", "")
        assert "HttpOnly" in set_cookie and "devflow_session=" in set_cookie
        cookie_val = set_cookie.split(";", 1)[0]

        code, overview, _ = _http_json(f"{base}/api/overview", headers={"Cookie": cookie_val})
        assert code == 200 and overview["project_count"] == 1

        # 4. Bearer token also works & NO secrets ever leaked
        for ep in ("/api/auth/status", "/api/overview", "/api/roles", "/api/projects"):
            code, payload, _ = _http_json(f"{base}{ep}", headers={"Authorization": f"Bearer {tok}"})
            assert code == 200
            raw_json = json.dumps(payload, ensure_ascii=False)
            assert "SUPER_SECRET_" not in raw_json
            assert tok not in raw_json
    finally:
        handle.stop()


def test_web_console_crud_hot_reload_and_sse(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path, require_auth_local=False)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    # Seed one task + plan.md + live log
    task = store.create_task(
        chat_id="oc_test", root_message_id="om_1", thread_id="om_1",
        project_id="rayctl", request_text="新增节点过滤", preset=None,
    )
    tdir = cfg.logs_dir / task.id
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "plan.md").write_text("# 完整方案\n测试内容", encoding="utf-8")
    (tdir / "120000-dev-r1-codex.live.log").write_text(
        "[12:00:01 ERR] codex_otel.log_only: noisy startup line\n"
        "[12:00:02 ERR] 515 passed in 1.2s\n"
        "[12:00:03 ERR] codex_otel.trace_safe: event.kind=response.completed error.message=Selected model is at capacity.\n",
        encoding="utf-8",
    )

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        # Static assets
        with urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200 and "AI Factory" in resp.read().decode("utf-8")

        # Task detail + SSE filtered stream
        code, detail, _ = _http_json(f"{base}/api/tasks/{task.id}")
        assert code == 200 and "完整方案" in detail["plan_md"]
        assert detail["log_files"] == ["120000-dev-r1-codex.live.log"]

        with urlopen(f"{base}/api/tasks/{task.id}/logs/stream?once=1", timeout=5) as resp:
            sse_text = resp.read().decode("utf-8")
        assert "noisy startup line" not in sse_text
        assert "515 passed" in sse_text
        assert "Selected model is at capacity" in sse_text

        # Project add + hot-reload into orch.cfg
        code, created, _ = _http_json(
            f"{base}/api/projects",
            method="POST",
            body={
                "id": "ai_factory",
                "label": "AI Factory",
                "repository": "RookieToExpert/AI_Factory",
                "default_branch": "main",
                "aliases": ["ai_factory", "devflow"],
                "stack": "Python 3.14",
                "description": "Self-hosted AI factory",
                "test_commands": [["pytest", "-v"]],
                "deploy": {"type": "none"},
            },
        )
        assert code == 200 and created["repository"] == "RookieToExpert/AI_Factory"
        assert "ai_factory" in orch.cfg.projects

        # Memory write + traversal rejection
        code, _, _ = _http_json(f"{base}/api/memory", method="PUT", body={"scope": "global", "key": None, "content": "统一规范"})
        assert code == 200
        code, mem, _ = _http_json(f"{base}/api/memory")
        assert code == 200 and mem["global"]["content"] == "统一规范"
        code, _, _ = _http_json(f"{base}/api/memory", method="PUT", body={"scope": "project", "key": "../evil", "content": "x"})
        assert code == 400

        # Schedule CRUD + metrics + cleanup
        code, sched, _ = _http_json(
            f"{base}/api/schedules",
            method="POST",
            body={"name": "每日巡检", "project_id": "rayctl", "cron_expr": "0 9 * * *", "mode": "inspect", "prompt": "检查状态"},
        )
        assert code == 200 and sched["name"] == "每日巡检"
        code, metrics, _ = _http_json(f"{base}/api/metrics/models")
        assert code == 200 and "gpt-6.2-astra" in metrics
        code, tok_metrics, _ = _http_json(f"{base}/api/metrics/tokens?days=all")
        assert code == 200 and set(tok_metrics.keys()) >= {"summary", "by_model", "by_stage", "by_project", "top_tasks"}
        assert "token_usage" in detail and "totals" in detail["token_usage"]
        code, cleaned, _ = _http_json(f"{base}/api/system/cleanup-worktrees", method="POST", body={})
        assert code == 200 and "cleaned_task_ids" in cleaned
    finally:
        handle.stop()


def test_task_query_and_api_pagination_contract(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    active = store.create_task(chat_id="c", root_message_id="active", thread_id=None, project_id="rayctl", request_text="active request", preset=None)
    done = store.create_task(chat_id="c", root_message_id="done", thread_id=None, project_id="rayctl", request_text="finished request", preset=None)
    store.update_task(done.id, status="DONE", pr_number=42)
    items, total = store.query_tasks(statuses=["DONE"], q="42", limit=10)
    assert total == 1 and items[0].id == done.id
    assert store.count_tasks_by_status()["DONE"] == 1

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        code, payload, headers = _http_json(f"{handle.url}/api/tasks?scope=active&limit=1")
        assert code == 200 and isinstance(payload, list) and len(payload) == 1 and headers["X-Total-Count"] == "1"
        code, payload, headers = _http_json(f"{handle.url}/api/tasks?scope=terminal&paged=1&limit=10")
        assert code == 200 and payload["total"] == 1 and payload["items"][0]["id"] == done.id and headers["X-Total-Count"] == "1"
        code, payload, _ = _http_json(f"{handle.url}/api/tasks?status=DONE&q=%25&limit=10")
        assert code == 200 and payload == []
        code, payload, _ = _http_json(f"{handle.url}/api/tasks?paged=1&q=RAYCTL")
        assert code == 200 and payload["total"] == 2
        assert {item["id"] for item in payload["items"]} == {active.id, done.id}
        for query in ("limit=0", "limit=201", "offset=-1", "scope=bad"):
            code, _, _ = _http_json(f"{handle.url}/api/tasks?{query}")
            assert code == 400
    finally:
        handle.stop()



def test_cmd_web_token_existing_and_rotate(tmp_path: Path, capsys):
    import argparse
    from devflow.main import cmd_web_token

    cfg_path, _ = _write_temp_config(tmp_path, require_auth_local=False)
    assert cmd_web_token(argparse.Namespace(config=str(cfg_path), rotate=False)) == 0
    first = capsys.readouterr().out.strip()
    assert len(first) >= 20

    # Calling again when token file already exists must not raise UnboundLocalError
    assert cmd_web_token(argparse.Namespace(config=str(cfg_path), rotate=False)) == 0
    second = capsys.readouterr().out.strip()
    assert second == first

    assert cmd_web_token(argparse.Namespace(config=str(cfg_path), rotate=True)) == 0
    rotated = capsys.readouterr().out.strip()
    assert rotated and rotated != first


def test_web_board_snapshot_auth_filter_version_and_no_subprocess(tmp_path: Path, monkeypatch):
    _, cfg = _write_temp_config(tmp_path, require_auth_local=True)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    first = store.create_task(chat_id="chat", root_message_id="root-board-1", thread_id="root-board-1", project_id="rayctl", request_text="第一项", preset=None)
    second = store.create_task(chat_id="chat", root_message_id="root-board-2", thread_id="root-board-2", project_id=None, request_text="第二项", preset=None)
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        code, _, _ = _http_json(f"{base}/api/board")
        assert code == 401
        token = _token(cfg)
        code, _, headers = _http_json(f"{base}/api/auth/login", method="POST", body={"token": token})
        assert code == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        auth = {"Cookie": cookie}
        calls = []
        monkeypatch.setattr("devflow.web.subprocess.run", lambda *args, **kwargs: calls.append(args) or (_ for _ in ()).throw(AssertionError("board must not invoke subprocess")))
        code, board, _ = _http_json(f"{base}/api/board?limit=120", headers=auth)
        assert code == 200 and board["version"] and board["tasks"]
        assert {task["id"] for task in board["tasks"]} == {first.id, second.id}
        code, unchanged, _ = _http_json(f"{base}/api/board?limit=120&since={board['version']}", headers=auth)
        assert code == 200 and unchanged["unchanged"] is True and unchanged["version"] == board["version"]
        code, filtered, _ = _http_json(f"{base}/api/board?project_id=rayctl", headers=auth)
        assert code == 200 and [task["id"] for task in filtered["tasks"]] == [first.id]
        code, _, _ = _http_json(f"{base}/api/board?limit=0", headers=auth)
        assert code == 400
        store.update_task(first.id, status="DONE")
        store.log_event(first.id, "test", "updated", "changed")
        code, changed, _ = _http_json(f"{base}/api/board?since={board['version']}", headers=auth)
        assert code == 200 and changed["version"] != board["version"] and changed["tasks"][0]["status"] == "DONE"
        assert calls == []
    finally:
        handle.stop()


def test_web_csrf_origin_content_type_and_host_protection(tmp_path: Path):
    import http.client

    _, cfg = _write_temp_config(
        tmp_path,
        require_auth_local=False,
        public_url="https://pub.example.test",
        allowed_origins=["https://console.example.test:8443"],
        allowed_hosts=["proxy.example.test"],
    )
    assert cfg.web.allowed_origins == ("https://console.example.test:8443",)
    assert cfg.web.allowed_hosts == ("proxy.example.test",)

    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    port = handle.server.server_address[1]

    def raw_req(method: str, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = dict(headers or {})
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    try:
        project_body = json.dumps({
            "id": "demo_csrf",
            "label": "Demo CSRF",
            "repository": "owner/demo",
            "default_branch": "main",
            "aliases": ["demo_csrf"],
            "stack": "Python",
            "description": "test",
            "test_commands": [],
            "deploy": {"type": "none"},
        }).encode("utf-8")

        # 1. Cross-site Origin on POST/DELETE rejected with 403 (including auth endpoints)
        status, _ = raw_req(
            "POST", "/api/projects", body=project_body,
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example", "Content-Type": "application/json"},
        )
        assert status == 403
        assert "demo_csrf" not in orch.cfg.projects

        status, _ = raw_req(
            "POST", "/api/auth/login", body=json.dumps({"token": _token(cfg)}).encode("utf-8"),
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example", "Content-Type": "application/json"},
        )
        assert status == 403

        status, _ = raw_req(
            "POST", "/api/auth/logout",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example"},
        )
        assert status == 403

        status, _ = raw_req(
            "DELETE", "/api/projects/rayctl",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example"},
        )
        assert status == 403

        # 2. Origin: null always rejected
        status, _ = raw_req(
            "POST", "/api/projects", body=project_body,
            headers={"Host": f"127.0.0.1:{port}", "Origin": "null", "Content-Type": "application/json"},
        )
        assert status == 403

        # 3. text/plain POST and PUT with body rejected with 415
        status, _ = raw_req(
            "POST", "/api/projects", body=project_body,
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"},
        )
        assert status == 415

        status, _ = raw_req(
            "PUT", "/api/memory", body=json.dumps({"scope": "global", "key": None, "content": "x"}).encode("utf-8"),
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain; charset=utf-8"},
        )
        assert status == 415

        status, _ = raw_req(
            "POST", "/api/auth/login", body=json.dumps({"token": _token(cfg)}).encode("utf-8"),
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"},
        )
        assert status == 415

        # 4. Empty-body POST allowed without Content-Type (e.g. logout / cleanup)
        status, payload = raw_req("POST", "/api/auth/logout", headers={"Host": f"127.0.0.1:{port}"})
        assert status == 200 and payload["authenticated"] is False

        status, payload = raw_req("POST", "/api/system/cleanup-worktrees", headers={"Host": f"127.0.0.1:{port}"})
        assert status == 200 and "cleaned_task_ids" in payload

        # 5. Same-origin Origin passes on JSON POST
        status, created = raw_req(
            "POST", "/api/projects", body=project_body,
            headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        assert status == 200 and created["id"] == "demo_csrf"

        # 6. No Origin (curl/script) JSON POST passes
        status, payload = raw_req(
            "POST", "/api/system/cleanup-worktrees", body=b"{}",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json; charset=utf-8"},
        )
        assert status == 200 and "cleaned_task_ids" in payload

        # 7. Allowed configured Origin passes
        status, payload = raw_req(
            "POST", "/api/system/cleanup-worktrees", body=b"{}",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "https://console.example.test:8443",
                "Content-Type": "application/json",
            },
        )
        assert status == 200 and "cleaned_task_ids" in payload

        # 8. DNS rebinding protection: malicious Host rejected on GET /api/board & /api/auth/status
        status, _ = raw_req("GET", "/api/board", headers={"Host": "evil.example"})
        assert status in (403, 421)

        status, _ = raw_req("GET", "/api/auth/status", headers={"Host": f"evil.example:{port}"})
        assert status in (403, 421)

        # 9. Valid hosts pass: 127.0.0.1, localhost, IPv6, LAN IP literal, configured hosts/origins/public_url
        for good_host in (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            f"192.168.10.20:{port}",
            "pub.example.test",
            "console.example.test:8443",
            "proxy.example.test",
        ):
            status, _ = raw_req("GET", "/api/board", headers={"Host": good_host})
            assert status == 200, f"expected 200 for Host={good_host}, got {status}"
    finally:
        handle.stop()


def test_history_query_filters_sorting_worktree_cleanup_and_live_telemetry(tmp_path: Path):
    from datetime import timedelta, timezone
    import time
    from urllib.parse import quote

    _, cfg = _write_temp_config(tmp_path, require_auth_local=False)
    store = TaskStore(cfg.db_path)
    registry = ProcessRegistry()
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=registry)

    now = datetime.now(timezone.utc)
    ts_old = (now - timedelta(days=45)).strftime("%Y-%m-%dT10:00:00Z")
    ts_mid = (now - timedelta(days=5)).strftime("%Y-%m-%dT10:00:00Z")
    ts_new = (now - timedelta(hours=3)).strftime("%Y-%m-%dT10:00:00Z")

    # Seed 6 terminal tasks (to verify recent_terminal <= 5) + 2 attention + 1 running
    term_ids = []
    for idx, (status, title, fin_ts) in enumerate([
        ("DONE", "历史归档旧任务", ts_old),
        ("FAILED", "修复鉴权超时异常", ts_mid),
        ("CANCELLED", "取消实验性分支", ts_mid),
        ("DONE", "优化构建缓存策略", ts_new),
        ("DONE", "新增定时巡检告警", ts_new),
        ("DONE", "重构任务历史检索页", ts_new),
    ]):
        t = store.create_task(
            chat_id="c", root_message_id=f"hist-m-{idx}", thread_id=None,
            project_id="rayctl", request_text=f"raw request {idx}", preset=None,
        )
        store.update_task(t.id, status=status, title=title, finished_at=fin_ts, pr_number=100 + idx, pr_url=f"https://github.com/x/y/pull/{100 + idx}")
        term_ids.append(t.id)

    # Create a worktree directory for the oldest terminal task and verify cleanup preserves finished_at
    wt_dir = cfg.worktrees_dir / term_ids[0]
    wt_dir.mkdir(parents=True, exist_ok=True)
    store.update_task(term_ids[0], worktree_path=str(wt_dir), touch_updated_at=False)
    before_cleanup = store.get_task(term_ids[0])
    assert before_cleanup is not None

    t_await = store.create_task(
        chat_id="c", root_message_id="att-go", thread_id=None,
        project_id="rayctl", request_text="rayctl: 新增缓存开关", preset=None,
    )
    store.update_task(t_await.id, status="AWAITING_GO", title="新增缓存开关")

    t_need = store.create_task(
        chat_id="c", root_message_id="att-need", thread_id=None,
        project_id="rayctl", request_text="rayctl: 解决冲突", preset=None,
    )
    store.update_task(
        t_need.id,
        status="NEEDS_USER",
        paused_stage="DEVELOPING",
        title="解决主干合并冲突",
        last_question="合并队列自动 rebase 冲突，请确认",
    )

    t_run = store.create_task(
        chat_id="c", root_message_id="run-live", thread_id=None,
        project_id="rayctl", request_text="rayctl: 实现实时遥测", preset=None,
    )
    store.update_task(t_run.id, status="DEVELOPING", title="实现实时遥测看板")
    store.record_token_usage(
        task_id=t_run.id, project_id="rayctl", stage="plan", step_label="plan",
        cli="agy", model="claude-opus-5-5-high", effort="high",
        uncached_input_tokens=1000, cached_input_tokens=2000, output_tokens=500,
        duration_sec=12.0, log_file="100000-plan-agy.live.log",
    )
    registry.set_activity(
        t_run.id,
        stage="dev",
        step_label="dev-r1",
        cli="codex",
        model="gpt-6.2-astra",
        effort="high",
        activity="调用工具 read_file",
    )

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url

        # 1. Cleanup terminal worktrees must NOT alter historical finished_at or updated_at
        code, cleaned, _ = _http_json(f"{base}/api/system/cleanup-worktrees", method="POST", body={})
        assert code == 200 and term_ids[0] in cleaned["cleaned_task_ids"]
        after_cleanup = store.get_task(term_ids[0])
        assert after_cleanup is not None
        assert after_cleanup.finished_at == before_cleanup.finished_at == ts_old
        assert after_cleanup.updated_at == before_cleanup.updated_at

        # 2. /api/board returns 4-section data, live telemetry, intervention reasons, recent_terminal <= 5, and stable version
        code, board1, _ = _http_json(f"{base}/api/board")
        assert code == 200
        assert board1["attention_tasks"] == 2
        assert board1["active_tasks"] == 1
        assert board1["terminal_total"] == 6
        assert len(board1["recent_terminal"]) == 5
        assert board1["recent_terminal"][-1]["id"] != term_ids[0]  # oldest excluded from top 5

        active_by_id = {item["id"]: item for item in board1["active_items"]}
        assert active_by_id[t_await.id]["needs_intervention"] is True
        assert active_by_id[t_await.id]["intervention_reason"] == "待确认方案"
        assert active_by_id[t_need.id]["needs_intervention"] is True
        assert active_by_id[t_need.id]["intervention_reason"] == "合并冲突待处理"

        run_item = active_by_id[t_run.id]
        assert run_item["display_title"] == "实现实时遥测看板"
        assert run_item["current_stage"] == "dev"
        assert run_item["current_step_label"] == "dev-r1"
        assert run_item["current_model"] == "gpt-6.2-astra"
        assert run_item["current_activity"] == "调用工具 read_file"
        assert run_item["live_started_at"] is not None
        assert run_item["base_elapsed_sec"] == 12.0
        assert run_item["elapsed_sec"] >= 12.0
        assert run_item["total_tokens"] == 3500

        # Wait briefly so elapsed_sec ticks forward; ?since= must STILL return unchanged=True!
        time.sleep(0.15)
        code, unchanged, _ = _http_json(f"{base}/api/board?since={board1['version']}")
        assert code == 200 and unchanged["unchanged"] is True and unchanged["version"] == board1["version"]

        # Updating live activity label immediately invalidates version
        registry.update_activity(t_run.id, "执行命令 pytest")
        code, board2, _ = _http_json(f"{base}/api/board?since={board1['version']}")
        assert code == 200 and board2["unchanged"] is False and board2["version"] != board1["version"]
        assert next(x for x in board2["active_items"] if x["id"] == t_run.id)["current_activity"] == "执行命令 pytest"

        # 3. /api/tasks search by task title AND by task ID
        code, by_title, _ = _http_json(f"{base}/api/tasks?scope=terminal&paged=1&q={quote('鉴权超时')}")
        assert code == 200 and by_title["total"] == 1 and by_title["items"][0]["id"] == term_ids[1]

        code, by_id, _ = _http_json(f"{base}/api/tasks?scope=terminal&paged=1&q={quote(term_ids[5])}")
        assert code == 200 and by_id["total"] == 1 and by_id["items"][0]["id"] == term_ids[5]

        # 4. /api/tasks time range filter (days & date_from/date_to) and finished_at sorting asc/desc
        code, recent_7d, _ = _http_json(f"{base}/api/tasks?scope=terminal&paged=1&days=7&sort=finished_at&order=asc")
        assert code == 200 and recent_7d["total"] == 5
        assert term_ids[0] not in {x["id"] for x in recent_7d["items"]}
        # Ascending by finished_at puts ts_mid before ts_new
        assert recent_7d["items"][0]["finished_at"] <= recent_7d["items"][-1]["finished_at"]

        old_day = ts_old[:10]
        code, only_old, _ = _http_json(
            f"{base}/api/tasks?scope=terminal&paged=1&date_from={old_day}&date_to={old_day}&sort=finished_at&order=desc"
        )
        assert code == 200 and only_old["total"] == 1 and only_old["items"][0]["id"] == term_ids[0]

        # 5. Invalid query parameters return HTTP 400
        for bad_qs in ("days=0", "days=abc", "date_from=2026-99-99", "date_to=bad", "sort=evil", "order=sideways"):
            code, _, _ = _http_json(f"{base}/api/tasks?{bad_qs}")
            assert code == 400, f"expected 400 for {bad_qs}, got {code}"
    finally:
        handle.stop()


def test_web_github_issues_config_and_manual_sync(tmp_path: Path):
    from unittest.mock import patch
    from devflow.github_issues import IssueSyncRunner

    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    fake_issues = [
        {
            "number": 42,
            "title": "Fix timeout bug",
            "body": "Repro steps",
            "labels": [{"name": "devflow"}],
            "author": {"login": "contributor"},
            "url": "https://github.com/RookieToExpert/rayctl/issues/42",
        },
        {
            "number": 43,
            "title": "Just a memo note",
            "body": "No trigger label",
            "labels": [],
            "author": {"login": "RookieToExpert"},
            "url": "https://github.com/RookieToExpert/rayctl/issues/43",
        },
    ]
    syncer = IssueSyncRunner(orch, fetcher=lambda _cfg, _proj: fake_issues)
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0, issue_syncer=syncer)
    base = handle.url
    try:
        # 1. Reject enabling sync with empty labels and empty title_prefix
        code, err, _ = _http_json(
            f"{base}/api/projects/rayctl",
            method="PUT",
            body={
                "label": "rayctl",
                "repository": "RookieToExpert/rayctl",
                "default_branch": "main",
                "aliases": ["rayctl"],
                "test_commands": [["go", "test", "./..."]],
                "deploy": {"type": "none"},
                "github_issues": {"enabled": True, "labels": [], "title_prefix": ""},
            },
        )
        assert code == 400 and "labels" in err["error"]

        # 2. Enable github_issues via PUT and verify hot reload in GET /api/projects
        code, saved, _ = _http_json(
            f"{base}/api/projects/rayctl",
            method="PUT",
            body={
                "label": "rayctl",
                "repository": "RookieToExpert/rayctl",
                "default_branch": "main",
                "aliases": ["rayctl"],
                "test_commands": [["go", "test", "./..."]],
                "deploy": {"type": "none"},
                "github_issues": {
                    "enabled": True,
                    "labels": ["devflow"],
                    "title_prefix": "[devflow]",
                    "ignore_labels": ["hold"],
                    "poll_interval_sec": 120,
                    "require_approval": True,
                    "auto_close": True,
                },
            },
        )
        assert code == 200 and saved["github_issues"]["enabled"] is True

        code, projects, _ = _http_json(f"{base}/api/projects")
        assert code == 200
        proj = next(p for p in projects if p["id"] == "rayctl")
        assert proj["github_issues"]["enabled"] is True
        assert proj["synced_issue_count"] == 0

        # 3. Trigger manual sync via POST /api/projects/rayctl/sync-issues
        with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path):
            code, sync_res, _ = _http_json(f"{base}/api/projects/rayctl/sync-issues", method="POST", body={})
        assert code == 200
        assert sync_res["scanned"] == 2
        assert sync_res["matched"] == 1
        assert sync_res["created"] == 1
        assert sync_res["skipped_filtered"] == 1
        assert sync_res["created_tasks"][0]["issue_number"] == 42

        # 4. Second manual sync is idempotent (0 new tasks)
        code, sync_res2, _ = _http_json(f"{base}/api/issues/sync", method="POST", body={})
        assert code == 200
        assert sync_res2["created"] == 0
        assert sync_res2["skipped_existing"] == 1

        # 5. Board exposes issue_number and issue_url
        code, board, _ = _http_json(f"{base}/api/board")
        assert code == 200
        task_item = next(t for t in board["tasks"] if t["issue_number"] == 42)
        assert task_item["issue_url"] == "https://github.com/RookieToExpert/rayctl/issues/42"

        # 6. Unknown project returns 404
        code, _, _ = _http_json(f"{base}/api/projects/nonexistent/sync-issues", method="POST", body={})
        assert code == 404
    finally:
        syncer.stop()
        handle.stop()


def test_web_github_issues_resync_api_and_flags(tmp_path: Path):
    from devflow.github_issues import IssueSyncRunner

    cfg_path, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    issue_state = {
        77: {
            "number": 77,
            "title": "[devflow] Resyncable bug",
            "body": "Initial body",
            "state": "OPEN",
            "labels": [{"name": "devflow"}],
            "author": {"login": "RookieToExpert"},
            "url": "https://github.com/RookieToExpert/rayctl/issues/77",
        }
    }
    syncer = IssueSyncRunner(
        orch,
        fetcher=lambda _c, _p: list(issue_state.values()),
        issue_fetcher=lambda _c, _p, num: dict(issue_state[num]),
    )
    syncer._run_plan_safe = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0, issue_syncer=syncer)
    base = handle.url
    try:
        # Enable github_issues with comment_on_issue=True
        code, updated, _ = _http_json(
            f"{base}/api/projects/rayctl",
            method="PUT",
            body={
                "label": "rayctl",
                "repository": "RookieToExpert/rayctl",
                "default_branch": "main",
                "aliases": ["rayctl"],
                "test_commands": [["go", "test", "./..."]],
                "deploy": {"type": "none"},
                "github_issues": {
                    "enabled": True,
                    "labels": ["devflow"],
                    "title_prefix": "[devflow]",
                    "comment_on_issue": True,
                },
            },
        )
        assert code == 200
        assert updated["github_issues"]["comment_on_issue"] is True

        # Initial sync creates t1 (PLANNING)
        code, sync1, _ = _http_json(f"{base}/api/projects/rayctl/sync-issues", method="POST", body={})
        assert code == 200 and sync1["created"] == 1
        t1_id = sync1["created_tasks"][0]["task_id"]

        # While active: can_resync_issue=False, resyncable_issue_count=0, resync APIs return 409
        code, detail1, _ = _http_json(f"{base}/api/tasks/{t1_id}")
        assert code == 200 and detail1["can_resync_issue"] is False
        code, projects, _ = _http_json(f"{base}/api/projects")
        assert code == 200
        ray = next(p for p in projects if p["id"] == "rayctl")
        assert ray["resyncable_issue_count"] == 0

        code, _, _ = _http_json(f"{base}/api/tasks/{t1_id}/resync-issue", method="POST", body={})
        assert code == 409
        code, _, _ = _http_json(f"{base}/api/projects/rayctl/issues/77/resync", method="POST", body={})
        assert code == 409

        # Non-issue task returns 400
        non_issue = store.create_task(
            chat_id="oc_test",
            root_message_id="web-plain-1",
            thread_id="web-plain-1",
            project_id="rayctl",
            request_text="manual task",
            preset=None,
        )
        code, _, _ = _http_json(f"{base}/api/tasks/{non_issue.id}/resync-issue", method="POST", body={})
        assert code == 400

        # Cancel t1 -> can_resync_issue=True across /api/board, /api/tasks, /api/tasks/<id> and /api/projects count=1
        orch.cancel_task(t1_id, reason="cancel test")
        code, board, _ = _http_json(f"{base}/api/board")
        assert code == 200
        b_t1 = next(x for x in board["recent_terminal"] if x["id"] == t1_id)
        assert b_t1["can_resync_issue"] is True

        code, tlist, _ = _http_json(f"{base}/api/tasks?scope=terminal&paged=1")
        assert code == 200
        l_t1 = next(x for x in tlist["items"] if x["id"] == t1_id)
        assert l_t1["can_resync_issue"] is True

        code, detail1_after, _ = _http_json(f"{base}/api/tasks/{t1_id}")
        assert code == 200 and detail1_after["can_resync_issue"] is True

        code, projects2, _ = _http_json(f"{base}/api/projects")
        ray2 = next(p for p in projects2 if p["id"] == "rayctl")
        assert ray2["resyncable_issue_count"] == 1

        # Closed issue returns 400
        issue_state[77]["state"] = "CLOSED"
        code, _, _ = _http_json(f"{base}/api/tasks/{t1_id}/resync-issue", method="POST", body={})
        assert code == 400

        # Reopen and resync via /api/tasks/<id>/resync-issue -> 200 and new task t2
        issue_state[77]["state"] = "OPEN"
        issue_state[77]["title"] = "[devflow] Resyncable bug v2"
        code, resynced, _ = _http_json(f"{base}/api/tasks/{t1_id}/resync-issue", method="POST", body={})
        assert code == 200
        t2_id = resynced["task_id"]
        assert t2_id != t1_id
        assert resynced["issue_number"] == 77

        # Fail t2 -> t1 must remain can_resync_issue=False while latest t2 is True
        orch.fail_task(t2_id, reason="failed test")
        code, d1, _ = _http_json(f"{base}/api/tasks/{t1_id}")
        code2, d2, _ = _http_json(f"{base}/api/tasks/{t2_id}")
        assert code == 200 and d1["can_resync_issue"] is False
        assert code2 == 200 and d2["can_resync_issue"] is True

        # Batch resync via /api/projects/<pid>/sync-issues with resync_terminated=True
        code, batch, _ = _http_json(
            f"{base}/api/projects/rayctl/sync-issues",
            method="POST",
            body={"resync_terminated": True},
        )
        assert code == 200
        assert batch["created"] == 1
        assert batch["resynced"] == 1
        t3_id = batch["created_tasks"][0]["task_id"]
        assert t3_id not in {t1_id, t2_id}

        # Mark t3 DONE -> resync returns 409
        store.update_task(t3_id, status="DONE")
        code, _, _ = _http_json(f"{base}/api/projects/rayctl/issues/77/resync", method="POST", body={})
        assert code == 409
    finally:
        syncer.stop()
        handle.stop()


def test_queued_task_visibility_across_board_overview_tasks_and_detail(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    t_run = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-301",
        thread_id="gh-rayctl-301",
        project_id="rayctl",
        request_text="Running plan task",
        preset=None,
        issue_number=301,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/301",
        title="Running plan",
        initial_status="PLANNING",
    )
    t_q1 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-302",
        thread_id="gh-rayctl-302",
        project_id="rayctl",
        request_text="Queued task 1",
        preset=None,
        issue_number=302,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/302",
        title="Queued 1",
        initial_status="QUEUED",
    )
    t_q2 = store.create_issue_task(
        chat_id="oc_test",
        root_message_id="gh-rayctl-303",
        thread_id="gh-rayctl-303",
        project_id="rayctl",
        request_text="Queued task 2",
        preset=None,
        issue_number=303,
        issue_url="https://github.com/RookieToExpert/rayctl/issues/303",
        title="Queued 2",
        initial_status="QUEUED",
    )
    assert t_run and t_q1 and t_q2

    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        # /api/board
        code, board, _ = _http_json(f"{base}/api/board")
        assert code == 200
        assert board["active_tasks"] == 1
        assert board["queued_tasks"] == 2
        assert board["counts"]["QUEUED"] == 2
        active_by_id = {item["id"]: item for item in board["active_items"]}
        assert t_run.id in active_by_id
        assert t_q1.id in active_by_id and t_q2.id in active_by_id
        q1_item = active_by_id[t_q1.id]
        assert q1_item["status"] == "QUEUED"
        assert q1_item["current_stage"] == "queued"
        assert q1_item["current_step_label"] == "queued"
        assert q1_item["current_activity"] == "排队等待规划并发槽位"
        assert q1_item["live_started_at"] is None

        # /api/overview
        code, ov, _ = _http_json(f"{base}/api/overview")
        assert code == 200
        assert ov["active_tasks"] == 1
        assert ov["queued_tasks"] == 2
        assert ov["counts"]["QUEUED"] == 2

        # /api/tasks?scope=active and /api/tasks?status=QUEUED
        code, active_list, _ = _http_json(f"{base}/api/tasks?scope=active")
        assert code == 200
        assert {item["id"] for item in active_list} == {t_run.id, t_q1.id, t_q2.id}

        code, queued_list, _ = _http_json(f"{base}/api/tasks?status=QUEUED")
        assert code == 200
        assert {item["id"] for item in queued_list} == {t_q1.id, t_q2.id}

        # /api/tasks/<id>
        code, detail, _ = _http_json(f"{base}/api/tasks/{t_q1.id}")
        assert code == 200
        assert detail["status"] == "QUEUED"
        assert detail["current_stage"] == "queued"
        assert detail["current_activity"] == "排队等待规划并发槽位"
        assert detail["live_started_at"] is None

        # Cancel queued task via action endpoint
        code, act, _ = _http_json(
            f"{base}/api/tasks/{t_q1.id}/action",
            method="POST",
            body={"action": "cancel"},
        )
        assert code == 202 and act["ok"] is True
        assert store.get_task(t_q1.id).status == "CANCELLED"
    finally:
        handle.stop()


def test_web_bots_roles_full_serialization_invalid_rollback_schedules_and_tasks_api(tmp_path: Path):
    import os
    import stat
    import time

    cfg_path, cfg = _write_temp_config(tmp_path)
    os.chmod(cfg_path, 0o640)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    base = handle.url
    try:
        # 1. PUT /api/bots/dev with effort=max, service_tier, and rich fallback
        code, updated, _ = _http_json(
            f"{base}/api/bots/dev",
            method="PUT",
            body={
                "cli": "codex",
                "model": "gpt-6.2-astra",
                "effort": "max",
                "timeout_sec": 2400,
                "idle_timeout_sec": 240,
                "heartbeat_sec": 200,
                "service_tier": "priority",
                "name": "核心开发",
                "description": "负责主开发",
                "system_prompt": "保持整洁",
                "mode": "workspace_write",
                "fallback": [
                    {
                        "cli": "codex",
                        "model": "gpt-6.2-sol",
                        "effort": "max",
                        "timeout_sec": 1800,
                        "idle_timeout_sec": 210,
                        "heartbeat_sec": 190,
                        "service_tier": "flex",
                        "system_prompt": "回退提示",
                    }
                ],
            },
        )
        assert code == 200
        assert updated["effort"] == "max"
        assert updated["service_tier"] == "priority"
        assert updated["fallback"][0]["service_tier"] == "flex"
        assert updated["fallback"][0]["timeout_sec"] == 1800

        # 2. Identity-only PUT /api/bots/dev preserves fallback & service_tier & timeouts
        code, id_only, _ = _http_json(
            f"{base}/api/bots/dev",
            method="PUT",
            body={"name": "新开发名", "description": "新描述"},
        )
        assert code == 200
        assert id_only["name"] == "新开发名"
        assert id_only["effort"] == "max"
        assert id_only["service_tier"] == "priority"
        assert id_only["timeout_sec"] == 2400
        assert id_only["fallback"][0]["service_tier"] == "flex"
        assert id_only["fallback"][0]["system_prompt"] == "回退提示"

        # 3. GET /api/bots and GET /api/roles both expose complete fallback fields & service_tier
        code, bots, _ = _http_json(f"{base}/api/bots")
        assert code == 200
        dev_bot = next(b for b in bots if b["id"] == "dev")
        assert dev_bot["effort"] == "max"
        assert dev_bot["service_tier"] == "priority"
        assert dev_bot["fallback"][0]["timeout_sec"] == 1800
        assert dev_bot["fallback"][0]["idle_timeout_sec"] == 210
        assert dev_bot["fallback"][0]["heartbeat_sec"] == 190
        assert dev_bot["fallback"][0]["service_tier"] == "flex"

        code, roles, _ = _http_json(f"{base}/api/roles")
        assert code == 200
        assert set(roles.keys()) >= {"supervisor", "dev", "audit", "release"}
        dev_role = roles["dev"]
        assert dev_role["role"] == "dev"
        assert dev_role["effort"] == "max"
        assert dev_role["service_tier"] == "priority"
        assert dev_role["name"] == "新开发名"
        assert dev_role["fallback"][0]["timeout_sec"] == 1800
        assert dev_role["fallback"][0]["service_tier"] == "flex"

        # 4. Invalid fallback (missing effort) returns 400 and leaves config.yaml bytes, mode, and orch.cfg untouched
        before_bytes = cfg_path.read_bytes()
        before_mode = stat.S_IMODE(cfg_path.stat().st_mode)
        code, err, _ = _http_json(
            f"{base}/api/roles/dev",
            method="PUT",
            body={"fallback": [{"cli": "codex", "model": "gpt-6.2-sol"}]},
        )
        assert code == 400 and err.get("error")
        assert cfg_path.read_bytes() == before_bytes
        assert stat.S_IMODE(cfg_path.stat().st_mode) == before_mode
        assert list(tmp_path.glob("*.tmp")) == []
        assert orch.cfg.roles["dev"].effort == "max"
        assert orch.cfg.roles["dev"].fallback[0].service_tier == "flex"

        # 5. Project argv with spaces preserved verbatim; empty argv rejected
        code, proj_res, _ = _http_json(
            f"{base}/api/projects/rayctl",
            method="PUT",
            body={
                "label": "rayctl",
                "repository": "RookieToExpert/rayctl",
                "aliases": ["rayctl"],
                "test_commands": [["pytest", "-k", "not slow"]],
                "deploy": {"type": "none"},
            },
        )
        assert code == 200
        assert proj_res["test_commands"] == [["pytest", "-k", "not slow"]]
        assert orch.cfg.projects["rayctl"].test_commands == (("pytest", "-k", "not slow"),)

        # 6. Schedules PUT omitting preset preserves DB value; invalid preset or unknown project returns 400
        code, sched, _ = _http_json(
            f"{base}/api/schedules",
            method="POST",
            body={
                "id": "sched-keep",
                "name": "Keep Preset",
                "project_id": "rayctl",
                "cron_expr": "0 9 * * *",
                "mode": "task",
                "prompt": "检查依赖",
                "preset": "heavy",
            },
        )
        assert code == 200 and sched["preset"] == "heavy"

        # PUT omitting preset keeps "heavy"
        code, sched2, _ = _http_json(
            f"{base}/api/schedules/sched-keep",
            method="PUT",
            body={
                "name": "Keep Preset Renamed",
                "project_id": "rayctl",
                "cron_expr": "0 10 * * *",
                "mode": "task",
                "prompt": "检查依赖",
            },
        )
        assert code == 200 and sched2["preset"] == "heavy" and sched2["name"] == "Keep Preset Renamed"

        # Invalid preset or unknown project_id -> 400
        code, _, _ = _http_json(
            f"{base}/api/schedules/sched-keep",
            method="PUT",
            body={"cron_expr": "0 10 * * *", "preset": "bad preset!"},
        )
        assert code == 400
        code, _, _ = _http_json(
            f"{base}/api/schedules",
            method="POST",
            body={"name": "Bad Proj", "project_id": "missing_proj", "cron_expr": "0 9 * * *", "mode": "task", "prompt": "x"},
        )
        assert code == 400

        # 7. POST /api/tasks composes project prefix & #preset identically to pre-refactor behavior
        captured_texts: list[str] = []
        orig_handle = orch.handle_incoming

        def _capture_incoming(msg):
            captured_texts.append(msg.text)
            return orig_handle(msg)

        orch.handle_incoming = _capture_incoming  # type: ignore[method-assign]
        code, task_resp, _ = _http_json(
            f"{base}/api/tasks",
            method="POST",
            body={"project_id": "rayctl", "preset": "fast", "request_text": "排查慢查询"},
        )
        assert code == 202 and task_resp.get("root_message_id")
        deadline = time.time() + 5
        while time.time() < deadline and not captured_texts:
            time.sleep(0.05)
        assert captured_texts == ["#fast rayctl: 排查慢查询"]
    finally:
        handle.stop()


def _init_local_git_repo(repo_dir: Path) -> str:
    import subprocess

    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bot@example.com"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_full_lifecycle_diff_api_ownership_untracked_and_bounds(tmp_path: Path):
    import subprocess
    from dataclasses import replace

    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    # Build a local mirror repo + real worktree inside cfg.worktrees_dir
    mirror = cfg.repos_dir / "rayctl"
    base_sha = _init_local_git_repo(mirror)
    wt = cfg.worktrees_dir / "DF-DIFF-001-rayctl"
    cfg.worktrees_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "devflow/df-diff-001", str(wt), base_sha],
        cwd=mirror, check=True, capture_output=True,
    )

    # Create task in DEVELOPING with tracked edit, untracked text, untracked binary, and symlink escape
    t_dev = store.create_task(
        chat_id="oc_test", root_message_id="om_diff_1", thread_id="om_diff_1",
        project_id="rayctl", request_text="diff test", preset=None,
    )
    store.update_task(t_dev.id, status="DEVELOPING", worktree_path=str(wt), base_sha=base_sha)

    (wt / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    (wt / "new_file.py").write_text("print('hi')\n", encoding="utf-8")
    (wt / "asset.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x01")
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("SUPER_SECRET_DO_NOT_READ\n", encoding="utf-8")
    (wt / "escape_link.txt").symlink_to(outside_secret)

    # Record git index bytes before diff query to prove read-only (no `git add -N`)
    git_dir_raw = subprocess.run(
        ["git", "rev-parse", "--git-dir"], cwd=wt, check=True, capture_output=True, text=True
    ).stdout.strip()
    index_path = (wt / git_dir_raw / "index").resolve()
    index_bytes_before = index_path.read_bytes()

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url

        # 1. Alive worktree with uncommitted + untracked changes
        code, d1, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d1["available"] is True
        assert d1["source"] == "worktree_vs_base"
        assert d1["file_count"] == 3  # README.md + new_file.py + asset.bin (symlink excluded)
        assert "new_file.py" in d1["untracked_files"]
        assert "asset.bin" in d1["untracked_files"]
        assert "escape_link.txt" not in d1["untracked_files"]
        assert "asset.bin" in d1["binary_files"]
        assert "+print('hi')" in d1["diff"]
        assert "SUPER_SECRET_DO_NOT_READ" not in d1["diff"]
        assert index_path.read_bytes() == index_bytes_before

        # 2. Clean worktree after commit -> committed_range
        (wt / "escape_link.txt").unlink()
        subprocess.run(["git", "add", "-A"], cwd=wt, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"{t_dev.id}: implement feature"], cwd=wt, check=True, capture_output=True)
        head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True).stdout.strip()
        store.update_task(t_dev.id, status="AUDITING", head_sha=head_sha)

        code, d2, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d2["available"] is True
        assert d2["source"] == "committed_range"
        assert d2["file_count"] == 3
        assert d2["untracked_files"] == []
        assert "asset.bin" in d2["binary_files"]

        # 3. Worktree removed -> squash merged commit verified by task.id
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=mirror, check=True, capture_output=True)
        (mirror / "feature.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.py"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"[{t_dev.id}] squash merge (#42)"], cwd=mirror, check=True, capture_output=True)
        squash_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, check=True, capture_output=True, text=True).stdout.strip()
        store.update_task(t_dev.id, status="DONE", worktree_path=None, merged_sha=squash_sha, pr_number=42)

        code, d3, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d3["available"] is True
        assert d3["source"] == "merged_commit"
        assert d3["file_count"] == 1
        assert "+x = 1" in d3["diff"]

        # 4. Concurrent merge mismatch: merged_sha points to another task's commit -> MUST degrade safely!
        (mirror / "other.py").write_text("other = True\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.py"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "[DF-OTHER-999] unrelated PR (#99)"], cwd=mirror, check=True, capture_output=True)
        other_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, check=True, capture_output=True, text=True).stdout.strip()
        store.update_task(t_dev.id, merged_sha=other_sha)

        code, d4, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d4["available"] is False
        assert d4["source"] == "unavailable"
        assert "归属无法核实" in d4["unavailable_reason"]
        assert d4["diff"] == ""
        assert "other = True" not in d4["diff"]

        # 5. Rebase mode: consecutive task commits C1, C2 on top of unrelated commit other_sha -> ONLY C1..C2 shown!
        orch.cfg = replace(orch.cfg, pipeline=replace(orch.cfg.pipeline, merge_method="rebase"))
        (mirror / "reb1.py").write_text("r1 = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "reb1.py"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"{t_dev.id}: rebase commit 1"], cwd=mirror, check=True, capture_output=True)
        (mirror / "reb2.py").write_text("r2 = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "reb2.py"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"{t_dev.id}: rebase commit 2"], cwd=mirror, check=True, capture_output=True)
        reb_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, check=True, capture_output=True, text=True).stdout.strip()
        store.update_task(t_dev.id, merged_sha=reb_head, base_sha=base_sha)

        code, d5, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d5["available"] is True
        assert d5["source"] == "committed_range"
        assert d5["file_count"] == 2
        assert "+r1 = 1" in d5["diff"] and "+r2 = 2" in d5["diff"]
        assert "other = True" not in d5["diff"]

        # 6. Merge commit (2 parents) where second parent matches task.id -> merged_commit
        orch.cfg = replace(orch.cfg, pipeline=replace(orch.cfg.pipeline, merge_method="merge"))
        subprocess.run(["git", "checkout", "-b", "feat-merge-test"], cwd=mirror, check=True, capture_output=True)
        (mirror / "merged_branch.py").write_text("mb = 42\n", encoding="utf-8")
        subprocess.run(["git", "add", "merged_branch.py"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"{t_dev.id}: branch work"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "main"], cwd=mirror, check=True, capture_output=True)
        subprocess.run(["git", "merge", "--no-ff", "feat-merge-test", "-m", "Merge feature branch"], cwd=mirror, check=True, capture_output=True)
        merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, check=True, capture_output=True, text=True).stdout.strip()
        store.update_task(t_dev.id, merged_sha=merge_sha)

        code, d6, _ = _http_json(f"{base}/api/tasks/{t_dev.id}/diff")
        assert code == 200
        assert d6["available"] is True
        assert d6["source"] == "merged_commit"
        assert "+mb = 42" in d6["diff"]

        # 7. Planning task (no worktree / no commits) -> 200 unavailable; unknown task -> 404; path escape -> 400
        t_plan = store.create_task(
            chat_id="oc_test", root_message_id="om_diff_2", thread_id="om_diff_2",
            project_id="rayctl", request_text="planning only", preset=None,
        )
        code, dp, _ = _http_json(f"{base}/api/tasks/{t_plan.id}/diff")
        assert code == 200 and dp["available"] is False and dp["source"] == "unavailable"

        code, _, _ = _http_json(f"{base}/api/tasks/DOES-NOT-EXIST/diff")
        assert code == 404

        store.update_task(t_plan.id, worktree_path=str(tmp_path))  # escapes cfg.worktrees_dir
        code, _, _ = _http_json(f"{base}/api/tasks/{t_plan.id}/diff")
        assert code == 400
    finally:
        handle.stop()

    # 8. Bounded output truncation via inspect_task_diff(max_bytes=...)
    from devflow.git_ops import inspect_task_diff

    t_big = store.create_task(
        chat_id="oc_test", root_message_id="om_diff_big", thread_id="om_diff_big",
        project_id="rayctl", request_text="big diff", preset=None,
    )
    (mirror / "big.txt").write_text(("LINE_" + "X" * 100 + "\n") * 500, encoding="utf-8")
    subprocess.run(["git", "add", "big.txt"], cwd=mirror, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", f"[{t_big.id}] add big file"], cwd=mirror, check=True, capture_output=True)
    big_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, check=True, capture_output=True, text=True).stdout.strip()
    t_big = store.update_task(t_big.id, status="DONE", merged_sha=big_sha)
    bounded = inspect_task_diff(cfg, cfg.projects["rayctl"], t_big, max_bytes=2048, max_diff_chars=100_000)
    assert bounded["available"] is True
    assert bounded["truncated"] is True
    assert len(bounded["diff"].encode("utf-8")) <= 2048


def test_list_payload_strips_large_review_and_test_json_while_detail_expands(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    t = store.create_task(
        chat_id="oc_test", root_message_id="om_bloat_1", thread_id="om_bloat_1",
        project_id="rayctl", request_text="bloat check", preset=None,
    )
    audit_obj = {"status": "changes_requested", "final_verdict": "changes_requested", "model_verdict": "approved", "overridden_by_tests": True, "summary": "override"}
    rel_obj = {"status": "ok", "final_verdict": "ok", "acceptance_checks": ["curl /healthz -> 200"]}
    runs_obj = [{"round": 1, "stage": "DEVELOPING", "passed": False, "exit_code": 1, "summary": "fail", "commands": [], "output_tail": "E" * 2500}]
    store.update_task(
        t.id,
        audit_review_json=json.dumps(audit_obj, ensure_ascii=False),
        release_review_json=json.dumps(rel_obj, ensure_ascii=False),
        test_runs_json=json.dumps(runs_obj, ensure_ascii=False),
    )

    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        base = handle.url
        code, items, _ = _http_json(f"{base}/api/tasks")
        assert code == 200 and len(items) == 1
        row = items[0]
        for forbidden in ("audit_review_json", "release_review_json", "test_runs_json", "audit_review", "release_review", "test_runs"):
            assert forbidden not in row

        code, detail, _ = _http_json(f"{base}/api/tasks/{t.id}")
        assert code == 200
        for raw_key in ("audit_review_json", "release_review_json", "test_runs_json"):
            assert raw_key not in detail
        assert detail["audit_review"]["overridden_by_tests"] is True
        assert detail["release_review"]["acceptance_checks"] == ["curl /healthz -> 200"]
        assert len(detail["test_runs"]) == 1 and detail["test_runs"][0]["exit_code"] == 1
    finally:
        handle.stop()


def test_drawer_quick_actions_tier_resume_stage_reopen_policy_schedules_and_sync_all(tmp_path: Path):
    from dataclasses import replace
    from devflow.config import GitHubIssuesConfig
    from devflow.github_issues import IssueSyncRunner

    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    # Add two GitHub-issues-enabled projects for sync_all exception isolation test
    p1 = replace(cfg.projects["rayctl"], github_issues=GitHubIssuesConfig(enabled=True, labels=("devflow",)))
    p2 = ProjectConfig(
        id="broken_proj",
        label="Broken Proj",
        aliases=("broken",),
        repository="RookieToExpert/broken",
        default_branch="main",
        stack="Python",
        description="",
        test_commands=(),
        github_issues=GitHubIssuesConfig(enabled=True, labels=("devflow",)),
    )
    cfg = replace(cfg, projects={"rayctl": p1, "broken_proj": p2})
    orch = Orchestrator(cfg, store, Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())

    def fake_fetcher(_cfg, proj):
        if proj.id == "broken_proj":
            raise RuntimeError("simulated gh error")
        return [{"number": 10, "title": "Fix bug", "body": "", "labels": [{"name": "devflow"}], "author": {"login": "dev"}, "url": "https://github.com/RookieToExpert/rayctl/issues/10", "state": "OPEN"}]

    syncer = IssueSyncRunner(orch, max_workers=2, fetcher=fake_fetcher)
    # Simulate hot-reload changing cfg.pipeline.issue_plan_concurrency to 5 while running pool stays 2
    orch.cfg = replace(orch.cfg, pipeline=replace(orch.cfg.pipeline, issue_plan_concurrency=5))

    # Schedule run with schedule_name/schedule_mode via LEFT JOIN
    store.upsert_schedule(
        schedule_id="daily_chk", name="每日巡检", project_id="rayctl",
        cron_expr="0 9 * * *", mode="inspect", prompt="check",
    )
    store.record_schedule_run("daily_chk", "ok", "## 巡检报告\n- 全部正常", task_id="DF-1225-001")

    plan_json = json.dumps({"title": "Demo Plan", "summary": "S", "project_id": "rayctl"}, ensure_ascii=False)
    t_go = store.create_task(chat_id="oc_test", root_message_id="om_act_1", thread_id="om_act_1", project_id="rayctl", request_text="a", preset=None)
    store.update_task(t_go.id, status="AWAITING_GO", tier="L", plan_json=plan_json)

    t_nu = store.create_task(chat_id="oc_test", root_message_id="om_act_2", thread_id="om_act_2", project_id="rayctl", request_text="b", preset=None)
    store.update_task(t_nu.id, status="NEEDS_USER", paused_stage="DEVELOPING", tier="M", plan_json=plan_json)

    t_rel_fail = store.create_task(chat_id="oc_test", root_message_id="om_act_3", thread_id="om_act_3", project_id="rayctl", request_text="c", preset=None)
    store.update_task(t_rel_fail.id, status="RELEASE_FAILED", merged_sha="abcdef1234567890")

    t_done = store.create_task(chat_id="oc_test", root_message_id="om_act_4", thread_id="om_act_4", project_id="rayctl", request_text="d", preset=None)
    store.update_task(t_done.id, status="DONE")

    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0, issue_syncer=syncer)
    try:
        base = handle.url

        # 1. Overview pipeline_policy shows effective max_workers=2 vs configured=5 (pending restart)
        code, ov, _ = _http_json(f"{base}/api/overview")
        assert code == 200
        pol = ov["pipeline_policy"]
        assert pol["issue_plan_concurrency"] == 2
        assert pol["issue_plan_concurrency_configured"] == 5
        assert pol["issue_plan_concurrency_pending_restart"] is True

        # 2. Schedule runs include schedule_name & schedule_mode
        code, runs, _ = _http_json(f"{base}/api/schedules/runs")
        assert code == 200 and len(runs) == 1
        assert runs[0]["schedule_name"] == "每日巡检"
        assert runs[0]["schedule_mode"] == "inspect"
        assert runs[0]["task_id"] == "DF-1225-001"

        # 3. Quick tier change: AWAITING_GO allows downgrade L -> S; NEEDS_USER(DEVELOPING) rejects M -> S but allows M -> L
        code, res, _ = _http_json(f"{base}/api/tasks/{t_go.id}/action", method="POST", body={"action": "set_tier", "tier": "S"})
        assert code == 200 and res["tier"] == "S" and res["changed"] is True

        code, _, _ = _http_json(f"{base}/api/tasks/{t_nu.id}/action", method="POST", body={"action": "set_tier", "tier": "S"})
        assert code == 400  # non-PLANNING downgrade forbidden

        code, res, _ = _http_json(f"{base}/api/tasks/{t_nu.id}/action", method="POST", body={"action": "set_tier", "tier": "L"})
        assert code == 200 and res["tier"] == "L"

        code, _, _ = _http_json(f"{base}/api/tasks/{t_done.id}/action", method="POST", body={"action": "set_tier", "tier": "L"})
        assert code == 400  # terminal state cannot change tier

        # 4. NEEDS_USER allowed_resume_stages & strict 400 rejection of illegal explicit resume_stage
        code, nu_detail, _ = _http_json(f"{base}/api/tasks/{t_nu.id}")
        assert code == 200
        assert nu_detail["allowed_resume_stages"] == ["PLANNING", "DEVELOPING"]

        code, _, _ = _http_json(
            f"{base}/api/tasks/{t_nu.id}/action",
            method="POST",
            body={"action": "retry", "text": "retry", "resume_stage": "AUDITING"},
        )
        assert code == 400  # no head_sha

        code, _, _ = _http_json(
            f"{base}/api/tasks/{t_nu.id}/action",
            method="POST",
            body={"action": "reply", "text": "go ahead", "resume_stage": "RELEASING"},
        )
        assert code == 400  # no head_sha / pr_url

        # 5. Terminal reopen validation
        code, _, _ = _http_json(f"{base}/api/tasks/{t_rel_fail.id}/action", method="POST", body={"action": "reopen", "text": "重新做"})
        assert code == 400  # RELEASE_FAILED excluded from reopen

        code, _, _ = _http_json(f"{base}/api/tasks/{t_done.id}/action", method="POST", body={"action": "reopen", "text": "好的"})
        assert code == 400  # trivial ack word rejected

        code, _, _ = _http_json(f"{base}/api/tasks/{t_done.id}/action", method="POST", body={"action": "reopen", "text": "   "})
        assert code == 400  # empty rejected

        # 6. Global POST /api/issues/sync isolates broken_proj error while rayctl succeeds
        code, sync_res, _ = _http_json(f"{base}/api/issues/sync", method="POST", body={"resync_terminated": False})
        assert code == 200
        assert sync_res["created"] == 1
        by_pid = {p["project_id"]: p for p in sync_res["projects"]}
        assert by_pid["rayctl"]["created"] == 1 and not by_pid["rayctl"].get("error")
        assert "simulated gh error" in by_pid["broken_proj"]["error"]
    finally:
        syncer.stop()
        handle.stop()
