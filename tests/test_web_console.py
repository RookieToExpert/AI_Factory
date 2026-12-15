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
