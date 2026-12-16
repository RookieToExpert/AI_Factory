"""Offline unit tests for read-only static snapshot export, readonly UI, and Pages publish script."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import yaml

from devflow.config import AppConfig, load_config
from devflow.export_static import (
    EXIT_CHANGED,
    EXIT_UNCHANGED,
    EXPECTED_OUTPUT_FILES,
    MAX_ERROR_CHARS,
    MAX_PLAN_MD_BYTES,
    export_static_snapshot,
    parse_snapshot_js,
    sanitize_text,
)
from devflow.main import main as cli_main
from devflow.store import TaskStore

ROOT = Path(__file__).parents[1]
READONLY_STATIC = ROOT / "devflow" / "static" / "readonly"
SCRIPTS = ROOT / "scripts"


def _make_config(tmp_path: Path) -> tuple[Path, AppConfig]:
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir(parents=True, exist_ok=True)
    for role in ("supervisor", "dev", "audit", "release"):
        (bots_dir / f"{role}.env").write_text(
            f"FEISHU_APP_ID=cli_{role}_example\nFEISHU_APP_SECRET=FEISHU_SECRET_{role.upper()}_DO_NOT_EXPORT\n",
            encoding="utf-8",
        )
    cfg_path = tmp_path / "config.yaml"
    raw = {
        "data_dir": str(tmp_path),
        "env_path": "/usr/bin:/bin",
        "proxy": {"http_proxy": "http://proxy.example.internal:8080"},
        "web": {"enabled": True, "host": "127.0.0.1", "port": 8787},
        "feishu": {
            "chat_id": "oc_sensitive_chat_id_999",
            "owner_open_id": "ou_sensitive_owner_id_888",
            "require_mention": True,
            "bots": {
                r: {"name": r, "env_file": str(bots_dir / f"{r}.env")}
                for r in ("supervisor", "dev", "audit", "release")
            },
        },
        "roles": {
            "supervisor": {"cli": "agy", "model": "model-plan-a", "effort": "high"},
            "dev": {"cli": "codex", "model": "model-dev-b", "effort": "high"},
            "audit": {"cli": "codex", "model": "model-audit-c", "effort": "medium"},
            "release": {"cli": "codex", "model": "model-rel-d", "effort": "low"},
        },
        "effort_presets": {},
        "pipeline": {"require_plan_approval": True, "max_rework": 2, "merge_method": "squash"},
        "projects": {
            "demo-app": {
                "label": "Demo App",
                "aliases": ["demo"],
                "repository": "example-org/demo-app",
                "default_branch": "main",
                "stack": "Python",
                "description": "PRIVATE_DESC_SHOULD_NOT_EXPORT",
                "setup_commands": [["pip", "install", "-e", "."]],
                "test_commands": [["pytest", "-q", "--secret-flag"]],
                "shared_links": [{"source": "/var/private/shared", "target": ".env.local"}],
                "deploy": {"type": "ssh_artifact", "ssh_host": "deploy.internal.example"},
            }
        },
    }
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return cfg_path, load_config(cfg_path)


def test_export_allowlist_excludes_sensitive_data_and_truncates(tmp_path: Path):
    cfg_path, cfg = _make_config(tmp_path)
    store = TaskStore(cfg.db_path)

    # Create memory, logs, diff artifacts that must never be exported
    mem_dir = cfg.memory_dir
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "global.md").write_text("GLOBAL_MEMORY_SECRET_SENTINEL", encoding="utf-8")

    task = store.create_task(
        chat_id="oc_chat_should_not_leak",
        root_message_id="om_root_should_not_leak",
        thread_id="omt_thread_should_not_leak",
        project_id="demo-app",
        request_text="Add health endpoint",
        preset="heavy",
    )
    long_error = "E" * 2500
    plan_payload = {
        "title": "Health Endpoint Plan",
        "summary": "Expose /healthz",
        "architecture_notes": "ARCH_NOTE_NOT_IN_ALLOWLIST",
        "_review": {
            "status": "revise",
            "model": "model-plan-a",
            "effort": "high",
            "duration_sec": 12.34,
            "summary": "Need timeout guard",
            "revised": True,
            "issues": [
                {
                    "severity": "major",
                    "point": "Missing timeout",
                    "evidence": "server.py:42",
                    "suggestion": "Set 5s timeout",
                    "internal_extra": "DROP_ME",
                }
            ],
            "responses": ["[采纳] #1 已设置 5s 超时"],
        },
    }
    store.update_task(
        task.id,
        status="AWAITING_GO",
        worktree_path=str(tmp_path / "worktrees" / task.id),
        branch_name="devflow/secret-branch",
        pr_number=42,
        pr_url="https://github.com/example-org/demo-app/pull/42",
        rework_count=1,
        dev_round=2,
        last_question="确认方案后回复 go",
        error_message=long_error,
        plan_json=json.dumps(plan_payload, ensure_ascii=False),
        last_review_json=json.dumps({"blocking_issues": ["LAST_REVIEW_SENTINEL"]}),
        tier="L",
        tier_reason="命中高风险关键词：security",
        tier_history=json.dumps([{"from": None, "to": "L", "reason": "TIER_HISTORY_SHOULD_NOT_EXPORT"}]),
    )
    store.append_user_note(task.id, "PLANNING", "USER_NOTE_SENTINEL")

    # Add 60 events with payload_json; only latest 50 without payload_json may appear
    for idx in range(60):
        store.log_event(
            task.id,
            "PLANNING",
            "step",
            f"event-summary-{idx:02d}",
            payload={"secret_payload": f"PAYLOAD_SENTINEL_{idx}", "_meta": {"model": "model-plan-a"}},
        )

    # Task log directory with plan.md (> 60KB) and raw logs that must not leak
    task_log_dir = cfg.logs_dir / task.id
    task_log_dir.mkdir(parents=True, exist_ok=True)
    big_plan_md = "# Plan Header\n\n" + ("计划正文内容ABC123\n" * 6000)
    (task_log_dir / "plan.md").write_text(big_plan_md, encoding="utf-8")
    (task_log_dir / "dev.live.log").write_text("LIVE_LOG_SENTINEL_DO_NOT_EXPORT\n", encoding="utf-8")
    (task_log_dir / "dev.log").write_text("RAW_LOG_SENTINEL_DO_NOT_EXPORT\n", encoding="utf-8")
    (task_log_dir / "changes.diff").write_text("DIFF_SENTINEL_DO_NOT_EXPORT\n", encoding="utf-8")
    (cfg.logs_dir / "devflow.log").write_text(
        f"2026-12-15 08:00:00 INFO Starting {task.id} stage=plan cli=agy model=model-plan-a\n"
        f"2026-12-15 08:00:05 INFO Finished {task.id} stage=plan cli=agy model=model-plan-a\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "pages-dist"
    res = export_static_snapshot(cfg=cfg, out_dir=out_dir, limit=200)
    assert res.exit_code == EXIT_CHANGED
    assert res.changed is True
    assert tuple(sorted(p.name for p in out_dir.iterdir())) == EXPECTED_OUTPUT_FILES

    # Check _headers directives
    headers_text = (out_dir / "_headers").read_text(encoding="utf-8")
    for directive in (
        "X-Robots-Tag: noindex, nofollow",
        "Cache-Control: private, no-store",
        "X-Frame-Options: DENY",
        "Referrer-Policy: no-referrer",
        "Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'none'; frame-ancestors 'none'",
    ):
        assert directive in headers_text

    raw_js = (out_dir / "data.js").read_text(encoding="utf-8")
    assert raw_js.startswith("window.DEVFLOW_SNAPSHOT = ")
    for forbidden in (
        "worktree_path",
        "chat_id",
        "root_message_id",
        "thread_id",
        "oc_chat_should_not_leak",
        "om_root_should_not_leak",
        "omt_thread_should_not_leak",
        "oc_sensitive_chat_id_999",
        "ou_sensitive_owner_id_888",
        "FEISHU_SECRET_SUPERVISOR_DO_NOT_EXPORT",
        "LIVE_LOG_SENTINEL_DO_NOT_EXPORT",
        "RAW_LOG_SENTINEL_DO_NOT_EXPORT",
        "DIFF_SENTINEL_DO_NOT_EXPORT",
        "GLOBAL_MEMORY_SECRET_SENTINEL",
        "PAYLOAD_SENTINEL_",
        "LAST_REVIEW_SENTINEL",
        "USER_NOTE_SENTINEL",
        "PRIVATE_DESC_SHOULD_NOT_EXPORT",
        "--secret-flag",
        "deploy.internal.example",
        "/var/private/shared",
        "ARCH_NOTE_NOT_IN_ALLOWLIST",
        "DROP_ME",
        "TIER_HISTORY_SHOULD_NOT_EXPORT",
    ):
        assert forbidden not in raw_js

    snap = parse_snapshot_js(raw_js)
    assert snap is not None
    assert set(snap.keys()) == {"generated_at", "snapshot_version", "counts", "projects", "tasks", "model_health"}
    assert len(snap["snapshot_version"]) == 16
    assert snap["counts"] == {"AWAITING_GO": 1}

    assert snap["projects"] == [
        {
            "id": "demo-app",
            "label": "Demo App",
            "repository": "example-org/demo-app",
            "default_branch": "main",
        }
    ]

    assert len(snap["tasks"]) == 1
    exported_task = snap["tasks"][0]
    expected_task_keys = {
        "id",
        "project_id",
        "status",
        "request_text",
        "preset",
        "tier",
        "tier_reason",
        "tier_source",
        "created_at",
        "updated_at",
        "pr_number",
        "pr_url",
        "rework_count",
        "dev_round",
        "last_question",
        "error_message",
        "plan_md",
        "plan",
        "events",
    }
    assert set(exported_task.keys()) == expected_task_keys
    assert exported_task["tier"] == "L"
    assert exported_task["tier_reason"] == "命中高风险关键词：security"
    assert exported_task["pr_number"] == 42
    assert exported_task["rework_count"] == 1
    assert exported_task["dev_round"] == 2
    assert len(exported_task["error_message"]) <= MAX_ERROR_CHARS
    assert len(exported_task["plan_md"].encode("utf-8")) <= MAX_PLAN_MD_BYTES
    assert exported_task["plan"]["title"] == "Health Endpoint Plan"
    assert exported_task["plan"]["summary"] == "Expose /healthz"
    assert exported_task["plan"]["_review"]["status"] == "revise"
    assert exported_task["plan"]["_review"]["revised"] is True
    assert exported_task["plan"]["_review"]["issues"][0]["point"] == "Missing timeout"

    assert len(exported_task["events"]) == 50
    assert exported_task["events"][0]["summary"] == "event-summary-10"
    assert exported_task["events"][-1]["summary"] == "event-summary-59"
    for ev in exported_task["events"]:
        assert set(ev.keys()) == {"stage", "kind", "summary", "created_at"}

    assert snap["model_health"]["model-plan-a"]["starts"] == 1
    assert snap["model_health"]["model-plan-a"]["completions"] == 1
    for counters in snap["model_health"].values():
        assert all(isinstance(v, int) for v in counters.values())


def test_export_redaction_home_path_and_script_escape(tmp_path: Path):
    _, cfg = _make_config(tmp_path)
    store = TaskStore(cfg.db_path)
    fake_home = "/home/example-operator"

    secrets_text = "\n".join(
        [
            "openai sk-proj1234567890abcdef9876",
            "gh1 ghp_1234567890abcdefghij",
            "gh2 github_pat_11ABCDEF0123456789_xyz",
            "slack1 xoxb-123456-abcdef",
            "slack2 xoxp-999999-ghijkl",
            "aws AKIAIOSFODNN7EXAMPLE",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtokenbody\n-----END RSA PRIVATE KEY-----",
            "api_key=super_secret_val",
            "password: my_pw_value",
            "CLOUDFLARE_API_TOKEN=cf_token_98765",
            f"path {fake_home}/work/demo.py",
            "xss </script><script>alert(1)</script>",
        ]
    )

    # Direct sanitizer check
    sanitized = sanitize_text(secrets_text, home_dir=fake_home)
    for leak in (
        "sk-proj1234567890abcdef9876",
        "ghp_1234567890abcdefghij",
        "github_pat_11ABCDEF0123456789_xyz",
        "xoxb-123456-abcdef",
        "xoxp-999999-ghijkl",
        "AKIAIOSFODNN7EXAMPLE",
        "MIIEowIBAAKCAQEAtokenbody",
        "super_secret_val",
        "my_pw_value",
        "cf_token_98765",
        fake_home,
    ):
        assert leak not in sanitized
    assert "[REDACTED]" in sanitized
    assert "~/work/demo.py" in sanitized

    # End-to-end export check including </script> escaping
    task = store.create_task(
        chat_id="oc_1",
        root_message_id="om_1",
        thread_id="omt_1",
        project_id="demo-app",
        request_text=secrets_text,
        preset=None,
    )
    (cfg.logs_dir / task.id).mkdir(parents=True, exist_ok=True)
    (cfg.logs_dir / task.id / "plan.md").write_text(
        f"查看 {fake_home}/repo/app.py 并测试 </script> 与 sk-abcdef1234567890abcdef",
        encoding="utf-8",
    )

    out_dir = tmp_path / "dist"
    export_static_snapshot(cfg=cfg, out_dir=out_dir, home_dir=fake_home)
    raw_js = (out_dir / "data.js").read_text(encoding="utf-8")

    assert "</script>" not in raw_js
    assert "<\\/script>" in raw_js
    assert fake_home not in raw_js
    assert "sk-abcdef1234567890abcdef" not in raw_js
    assert "AKIAIOSFODNN7EXAMPLE" not in raw_js
    assert "MIIEowIBAAKCAQEAtokenbody" not in raw_js
    assert "~/repo/app.py" in raw_js

    parsed = parse_snapshot_js(raw_js)
    assert parsed is not None
    assert "</script>" in parsed["tasks"][0]["plan_md"]


def test_export_unchanged_returns_exit_code_3_without_rewriting(tmp_path: Path):
    cfg_path, cfg = _make_config(tmp_path)
    store = TaskStore(cfg.db_path)
    task = store.create_task(
        chat_id="oc_1",
        root_message_id="om_1",
        thread_id=None,
        project_id="demo-app",
        request_text="Initial task",
        preset=None,
    )
    out_dir = tmp_path / "dist"

    rc1 = cli_main(["--config", str(cfg_path), "export-static", "--out", str(out_dir)])
    assert rc1 == EXIT_CHANGED

    data_js = out_dir / "data.js"
    stat_before = data_js.stat()
    content_before = data_js.read_bytes()

    rc2 = cli_main(["--config", str(cfg_path), "export-static", "--out", str(out_dir)])
    assert rc2 == EXIT_UNCHANGED
    assert data_js.read_bytes() == content_before
    assert data_js.stat().st_mtime_ns == stat_before.st_mtime_ns
    assert data_js.stat().st_ino == stat_before.st_ino

    # Mutate task status -> should rewrite and exit 0
    store.update_task(task.id, status="DONE")
    rc3 = cli_main(["--config", str(cfg_path), "export-static", "--out", str(out_dir)])
    assert rc3 == EXIT_CHANGED
    assert data_js.read_bytes() != content_before


def test_export_empty_flag_produces_placeholder_without_tasks(tmp_path: Path):
    cfg_path, cfg = _make_config(tmp_path)
    store = TaskStore(cfg.db_path)
    store.create_task(
        chat_id="oc_1",
        root_message_id="om_1",
        thread_id=None,
        project_id="demo-app",
        request_text="Sensitive real task that must not be in --empty",
        preset=None,
    )
    out_dir = tmp_path / "dist-empty"

    rc = cli_main(["--config", str(cfg_path), "export-static", "--out", str(out_dir), "--empty"])
    assert rc == EXIT_CHANGED
    raw = (out_dir / "data.js").read_text(encoding="utf-8")
    assert "Sensitive real task" not in raw
    snap = parse_snapshot_js(raw)
    assert snap is not None
    assert snap["tasks"] == []
    assert snap["projects"] == []
    assert snap["counts"] == {}
    assert snap["model_health"] == {}


def test_export_opens_db_readonly_without_mutating_file_or_legacy_schema(tmp_path: Path):
    _, cfg = _make_config(tmp_path)
    db_path = cfg.db_path

    # Create a legacy SQLite DB missing newer columns (like dev_round) in rollback journal mode
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            chat_id TEXT NOT NULL,
            root_message_id TEXT NOT NULL UNIQUE,
            thread_id TEXT,
            project_id TEXT,
            request_text TEXT NOT NULL,
            preset TEXT,
            status TEXT NOT NULL,
            pr_number INTEGER,
            pr_url TEXT,
            rework_count INTEGER NOT NULL DEFAULT 0,
            plan_json TEXT,
            last_question TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            kind TEXT NOT NULL,
            summary TEXT NOT NULL,
            payload_json TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO tasks (
            id, chat_id, root_message_id, project_id, request_text, status, created_at, updated_at
        ) VALUES (
            'DF-1215-001', 'oc_legacy', 'om_legacy', 'demo-app', 'Legacy task', 'PLANNING',
            '2026-12-15T01:00:00Z', '2026-12-15T01:05:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    os.chmod(db_path, 0o444)
    try:
        before_bytes = db_path.read_bytes()
        before_sha = hashlib.sha256(before_bytes).hexdigest()
        before_mtime = db_path.stat().st_mtime_ns

        out_dir = tmp_path / "dist-ro"
        res = export_static_snapshot(cfg=cfg, out_dir=out_dir)
        assert res.exit_code == EXIT_CHANGED
        assert res.task_count == 1

        after_bytes = db_path.read_bytes()
        assert hashlib.sha256(after_bytes).hexdigest() == before_sha
        assert db_path.stat().st_mtime_ns == before_mtime
        assert not (tmp_path / "state.db-wal").exists()
        assert not (tmp_path / "state.db-shm").exists()

        snap = parse_snapshot_js((out_dir / "data.js").read_text(encoding="utf-8"))
        assert snap is not None
        assert snap["tasks"][0]["id"] == "DF-1215-001"
        assert snap["tasks"][0]["dev_round"] == 0
        assert snap["tasks"][0]["tier"] is None
        assert snap["tasks"][0]["tier_reason"] is None
    finally:
        os.chmod(db_path, 0o644)


def test_readonly_page_syntax_csp_and_pure_functions():
    html = (READONLY_STATIC / "index.html").read_text(encoding="utf-8")
    js = (READONLY_STATIC / "readonly.js").read_text(encoding="utf-8")
    css = (READONLY_STATIC / "readonly.css").read_text(encoding="utf-8")

    # No inline script bodies or inline event handlers (CSP script-src 'self')
    for match in re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script>", html, re.IGNORECASE):
        attrs, body = match.group(1), match.group(2)
        assert "src=" in attrs
        assert body.strip() == ""
    assert not re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE)
    assert "操作请在飞书或本地控制台进行" in html
    assert "只读快照" in html
    assert "快照可能已过期" in html
    assert ":root" in css

    # Zero network calls in readonly.js
    for forbidden_api in ("fetch(", "XMLHttpRequest", "EventSource", "WebSocket", "sendBeacon"):
        assert forbidden_api not in js

    subprocess.run(["node", "--check", str(READONLY_STATIC / "readonly.js")], check=True, capture_output=True, text=True)

    node_test = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[1], "utf8");
const sandbox = { console, URLSearchParams };
vm.runInNewContext(source, sandbox, { filename: "readonly.js" });

const ro = sandbox.__DEVFLOW_READONLY__;
assert.ok(ro, "expected __DEVFLOW_READONLY__ exports");

// esc
assert.equal(ro.esc(`<script>"&'`), "&lt;script&gt;&quot;&amp;&#39;");

// markdown XSS + rendering
const md = ro.renderMarkdown([
  "# Title <script>alert(1)</script>",
  "",
  "- item with **bold** and `<code>`",
  "- [bad](javascript:alert(1)) and [ok](https://example.com/pr/1)",
  "",
  "| ColA | ColB |",
  "| --- | --- |",
  "| v1 | <img src=x onerror=alert(1)> |",
  "",
  "```js",
  "const x = '<tag>';",
  "```",
].join("\n"));
assert.ok(md.includes("<h2>Title &lt;script&gt;alert(1)&lt;/script&gt;</h2>"));
assert.ok(md.includes("<strong>bold</strong>"));
assert.ok(md.includes("<code>&lt;code&gt;</code>"));
assert.ok(!md.includes("javascript:alert"));
assert.ok(md.includes('href="#"'));
assert.ok(md.includes('href="https://example.com/pr/1"'));
assert.ok(!md.includes("<img "));
assert.ok(md.includes("&lt;img src=x onerror=alert(1)&gt;"));
assert.ok(md.includes('<pre class="md-code"><code>const x = &#39;&lt;tag&gt;&#39;;\n</code></pre>'));

// groupTasks
const sampleTasks = [
  { id: "T1", project_id: "p1", status: "PLANNING", request_text: "plan auth" },
  { id: "T2", project_id: "p1", status: "DEVELOPING", request_text: "dev cache" },
  { id: "T3", project_id: "p2", status: "AWAITING_GO", request_text: "ready", last_question: "confirm?" },
  { id: "T4", project_id: "p2", status: "NEEDS_USER", request_text: "blocked", last_question: "need input" },
  { id: "T5", project_id: "p1", status: "DONE", request_text: "shipped" },
  { id: "T6", project_id: "p2", status: "FAILED", request_text: "boom" },
  { id: "T7", project_id: "p2", status: "CANCELLED", request_text: "stop" },
];
const grouped = ro.groupTasks(sampleTasks);
assert.deepEqual(Array.from(grouped.active, t => t.id), ["T1", "T2"]);
assert.deepEqual(Array.from(grouped.awaiting, t => t.id), ["T3"]);
assert.deepEqual(Array.from(grouped.needs_user, t => t.id), ["T4"]);
assert.deepEqual(Array.from(grouped.terminal, t => t.id), ["T5", "T6", "T7"]);

// filterTasks
assert.deepEqual(Array.from(ro.filterTasks(sampleTasks, { project: "p1" }), t => t.id), ["T1", "T2", "T5"]);
assert.deepEqual(Array.from(ro.filterTasks(sampleTasks, { query: "need input" }), t => t.id), ["T4"]);

// staleness (> 15 min)
const nowMs = Date.parse("2026-12-15T10:30:00Z");
assert.equal(ro.isSnapshotStale("2026-12-15T10:20:00Z", nowMs), false);
assert.equal(ro.isSnapshotStale("2026-12-15T10:15:00Z", nowMs), false);
assert.equal(ro.isSnapshotStale("2026-12-15T10:14:59Z", nowMs), true);
assert.equal(ro.isSnapshotStale("", nowMs), true);

// Beijing time conversion (UTC+8)
assert.equal(ro.formatBeijingHHMM("2026-12-15T08:05:00Z"), "16:05");
assert.equal(ro.formatBeijingHHMM("2026-12-15T17:30:00Z"), "01:30");

// Hash parsing
assert.equal(ro.parseTaskHash("#task=DF-1215-001"), "DF-1215-001");
assert.equal(ro.parseTaskHash("#task=../bad"), null);
assert.equal(ro.parseTaskHash(""), null);

// Card & Detail rendering escape untrusted text
const cardHtml = ro.renderTaskCard({
  id: "DF-1",
  project_id: "p1",
  status: "NEEDS_USER",
  request_text: "<b>req</b>",
  last_question: "<script>bad()</script>",
  pr_url: "javascript:alert(1)",
  rework_count: 2,
  updated_at: "2026-12-15T08:05:00Z",
}, { p1: "Proj <1>" });
assert.ok(cardHtml.includes("&lt;script&gt;bad()&lt;/script&gt;"));
assert.ok(cardHtml.includes("Proj &lt;1&gt;"));
assert.ok(!cardHtml.includes("javascript:alert"));
assert.ok(cardHtml.includes("返工 2 次"));

const detailHtml = ro.renderTaskDetail({
  id: "DF-1",
  project_id: "p1",
  status: "AWAITING_GO",
  request_text: "req",
  plan_md: "## Scope\n- step 1",
  plan: {
    title: "Plan A",
    summary: "Summary A",
    _review: {
      status: "revise",
      model: "model-x",
      revised: true,
      summary: "Review summary",
      issues: [{ severity: "major", point: "check <x>", evidence: "a.py", suggestion: "fix" }],
      responses: ["[采纳] #1 fixed"],
    },
  },
  events: [{ stage: "PLANNING", kind: "plan_review", summary: "ok <ev>", created_at: "2026-12-15T08:05:00Z" }],
  created_at: "2026-12-15T08:00:00Z",
  updated_at: "2026-12-15T08:05:00Z",
}, { p1: "Proj 1" });
assert.ok(detailHtml.includes("交叉复核"));
assert.ok(detailHtml.includes("check &lt;x&gt;"));
assert.ok(detailHtml.includes("ok &lt;ev&gt;"));
"""
    subprocess.run(
        ["node", "-e", node_test, str(READONLY_STATIC / "readonly.js")],
        check=True,
        capture_output=True,
        text=True,
    )


def _write_fake_bin(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def test_publish_pages_script_syntax_and_guards(tmp_path: Path):
    publish_sh = SCRIPTS / "publish_pages.sh"
    launchd_sh = SCRIPTS / "install_pages_launchd.sh"

    subprocess.run(["bash", "-n", str(publish_sh)], check=True, capture_output=True, text=True)
    subprocess.run(["bash", "-n", str(launchd_sh)], check=True, capture_output=True, text=True)

    devflow_dir = tmp_path / "devflow-data"
    devflow_dir.mkdir()
    cfg_path, cfg = _make_config(devflow_dir)
    store = TaskStore(cfg.db_path)
    store.create_task(
        chat_id="oc_1",
        root_message_id="om_1",
        thread_id=None,
        project_id="demo-app",
        request_text="Publish script test task",
        preset=None,
    )

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    curl_log = tmp_path / "curl.log"
    npx_log = tmp_path / "npx.log"

    _write_fake_bin(
        fake_bin,
        "curl",
        f'echo "$*" >> "{curl_log}"\nprintf "%s" "$FAKE_CURL_OUTPUT"',
    )
    _write_fake_bin(
        fake_bin,
        "npx",
        f'echo "$*" >> "{npx_log}"\necho "FAKE_WRANGLER_OK"',
    )

    env_file = tmp_path / "pages.env"
    secret_token = "cf_secret_token_should_never_echo_12345"
    env_file.write_text(
        "\n".join(
            [
                "PAGES_PROJECT=devflow-example",
                "PAGES_HOST=devflow-example.pages.dev",
                f"CLOUDFLARE_API_TOKEN={secret_token}",
                "CLOUDFLARE_ACCOUNT_ID=0123456789abcdef0123456789abcdef",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    py_path_entries = [str(ROOT)]
    if os.environ.get("PYTHONPATH"):
        py_path_entries.append(os.environ["PYTHONPATH"])

    def _run_publish(*args: str, curl_out: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "HOME": str(fake_home),
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "PYTHONPATH": ":".join(py_path_entries),
            "DEVFLOW_DIR": str(devflow_dir),
            "DEVFLOW_CONFIG": str(cfg_path),
            "DEVFLOW_PYTHON": sys.executable,
            "DEVFLOW_PAGES_ENV": str(env_file),
            "FAKE_CURL_OUTPUT": curl_out,
        }
        return subprocess.run(
            ["bash", str(publish_sh), *args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
        )

    # 1. Refuse when pages.env permission is not 600
    os.chmod(env_file, 0o644)
    res_perm = _run_publish(curl_out="302 https://example-team.cloudflareaccess.com/cdn-cgi/access/login")
    assert res_perm.returncode != 0
    assert "600" in res_perm.stderr
    assert not npx_log.exists()
    assert secret_token not in (res_perm.stdout + res_perm.stderr)

    # Fix permissions to 600
    os.chmod(env_file, 0o600)

    # 2. Refuse when curl returns non-302 (e.g. 200 public page)
    res_200 = _run_publish(curl_out="200 ")
    assert res_200.returncode != 0
    assert not npx_log.exists()
    assert secret_token not in (res_200.stdout + res_200.stderr)

    # Clean dist so next run triggers export again
    dist_dir = devflow_dir / "pages-dist"
    for p in list(dist_dir.iterdir()):
        p.unlink()
    dist_dir.rmdir()

    # 3. Refuse when curl redirects to a non-cloudflareaccess host
    res_bad_host = _run_publish(curl_out="302 https://evil.example.com/login")
    assert res_bad_host.returncode != 0
    assert not npx_log.exists()

    for p in list(dist_dir.iterdir()):
        p.unlink()
    dist_dir.rmdir()

    # 4. Succeed when curl redirects 302 to *.cloudflareaccess.com
    res_ok = _run_publish(curl_out="302 https://example-team.cloudflareaccess.com/cdn-cgi/access/login")
    assert res_ok.returncode == 0, res_ok.stderr
    assert secret_token not in (res_ok.stdout + res_ok.stderr)
    assert npx_log.is_file()
    npx_args = npx_log.read_text(encoding="utf-8").strip()
    assert "--yes wrangler@3 pages deploy" in npx_args
    assert "--project-name devflow-example --branch main --commit-dirty=true" in npx_args

    # 5. Second run with unchanged snapshot exits 0 without calling curl or npx
    curl_count_before = len(curl_log.read_text(encoding="utf-8").splitlines())
    npx_count_before = len(npx_log.read_text(encoding="utf-8").splitlines())
    res_unchanged = _run_publish(curl_out="200 ")
    assert res_unchanged.returncode == 0
    assert "快照无变化" in res_unchanged.stdout
    assert len(curl_log.read_text(encoding="utf-8").splitlines()) == curl_count_before
    assert len(npx_log.read_text(encoding="utf-8").splitlines()) == npx_count_before

    # 6. --first-deploy --empty skips curl check and deploys verified empty snapshot
    for p in list(dist_dir.iterdir()):
        p.unlink()
    dist_dir.rmdir()
    res_first = _run_publish("--first-deploy", "--empty", curl_out="200 ")
    assert res_first.returncode == 0, res_first.stderr
    assert len(curl_log.read_text(encoding="utf-8").splitlines()) == curl_count_before
    assert len(npx_log.read_text(encoding="utf-8").splitlines()) == npx_count_before + 1
    empty_snap = parse_snapshot_js((dist_dir / "data.js").read_text(encoding="utf-8"))
    assert empty_snap is not None
    assert empty_snap["tasks"] == []
    assert empty_snap["projects"] == []


def test_export_static_and_readonly_ui_support_queued_status(tmp_path: Path):
    _, cfg = _make_config(tmp_path)
    store = TaskStore(cfg.db_path)
    t_q = store.create_issue_task(
        chat_id="oc_1",
        root_message_id="gh-demo-app-9",
        thread_id="gh-demo-app-9",
        project_id="demo-app",
        request_text="[GitHub Issue #9] Queued feature",
        preset=None,
        issue_number=9,
        issue_url="https://github.com/example-org/demo-app/issues/9",
        title="Queued feature",
        initial_status="QUEUED",
    )
    assert t_q is not None

    out_dir = tmp_path / "pages-queued"
    res = export_static_snapshot(cfg=cfg, out_dir=out_dir, limit=50)
    assert res.exit_code == EXIT_CHANGED
    snap = parse_snapshot_js((out_dir / "data.js").read_text(encoding="utf-8"))
    assert snap is not None
    assert snap["counts"] == {"QUEUED": 1}
    assert len(snap["tasks"]) == 1
    assert snap["tasks"][0]["status"] == "QUEUED"
    assert set(snap["tasks"][0].keys()) == {
        "id",
        "project_id",
        "status",
        "request_text",
        "preset",
        "tier",
        "tier_reason",
        "tier_source",
        "created_at",
        "updated_at",
        "pr_number",
        "pr_url",
        "rework_count",
        "dev_round",
        "last_question",
        "error_message",
        "plan_md",
        "plan",
        "events",
    }

    node_check = r"""
const assert = require("node:assert/strict");
const ro = require(process.argv[1]);
const qTask = {
  id: "DF-Q-1",
  project_id: "demo-app",
  status: "QUEUED",
  request_text: "[GitHub Issue #9] Queued feature",
  plan_md: "",
  plan: null,
  events: [],
  created_at: "2026-12-16T01:00:00Z",
  updated_at: "2026-12-16T01:00:00Z",
};
const groups = ro.groupTasks([qTask]);
assert.equal(groups.active.length, 1);
assert.equal(groups.active[0].id, "DF-Q-1");
const cardHtml = ro.renderTaskCard(qTask, { "demo-app": "Demo App" });
assert.ok(cardHtml.includes("排队中"));
assert.ok(cardHtml.includes("排队等待规划并发槽位"));
const detailHtml = ro.renderTaskDetail(qTask, { "demo-app": "Demo App" });
assert.ok(detailHtml.includes("排队中"));
assert.ok(detailHtml.includes("任务正在排队等待规划并发槽位"));
"""
    subprocess.run(["node", "-e", node_check, str(READONLY_STATIC / "readonly.js")], check=True)
