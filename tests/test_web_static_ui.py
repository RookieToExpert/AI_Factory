"""Static UI and asset delivery regression tests."""
from __future__ import annotations

from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen
import re
import subprocess

from devflow.feishu import Notifier
from devflow.pipeline import Orchestrator
from devflow.runners import ProcessRegistry
from devflow.scheduler import ScheduleRunner
from devflow.store import TaskStore
from devflow.web import start_web_server
from tests.test_web_console import _DummyRunner, _write_temp_config

ROOT = Path(__file__).parents[1]
STATIC = ROOT / "devflow" / "static"


def _get(url: str):
    try:
        return urlopen(url, timeout=5)
    except HTTPError as exc:
        return exc


def test_static_assets_and_font_cache_headers(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    orch = Orchestrator(cfg, TaskStore(cfg.db_path), Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        favicon_bytes = (STATIC / "favicon.svg").read_bytes()
        assert b"<svg" in favicon_bytes and b"var(" not in favicon_bytes
        with urlopen(handle.url + "/static/favicon.svg", timeout=5) as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("image/svg+xml")
            assert response.read() == favicon_bytes
        with urlopen(handle.url + "/favicon.ico", timeout=5) as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("image/svg+xml")
            assert response.read() == favicon_bytes
        for path, mime in (("/", "text/html"), ("/static/styles.css", "text/css"), ("/static/app.js", "text/javascript")):
            with urlopen(handle.url + path, timeout=5) as response:
                assert response.status == 200
                assert response.headers["Content-Type"].startswith(mime)
                assert response.headers["Cache-Control"] == "no-cache"
        for font in sorted((STATIC / "fonts").glob("*.woff2")):
            with urlopen(f"{handle.url}/static/fonts/{font.name}", timeout=5) as response:
                assert response.status == 200
                assert response.headers["Content-Type"].startswith("font/woff2")
                assert "immutable" in response.headers["Cache-Control"]
                assert response.read() == font.read_bytes()
        for path in ("/static/fonts/../web.py", "/static/..%2fweb.py", "/static/fonts/x.ttf", "/static/fonts/missing.woff2", "/static/web.py"):
            response = _get(handle.url + path)
            assert response.status == 404
    finally:
        handle.stop()


def test_static_ui_contract_and_contrast():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert not re.search(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", html + js)
    for token in ("@font-face", "IBM Plex Mono", ":focus-visible", "prefers-reduced-motion", "color-scheme", "tabular-nums", ".form-grid", ".pipeline"):
        assert token in css
    assert "Inter" not in css
    assert 'role="dialog"' in html and 'aria-modal="true"' in html
    assert '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in html
    assert '<link rel="apple-touch-icon" href="/static/favicon.svg">' in html
    assert 'aria-live="polite"' in html and 'data-theme' in html
    refs = re.findall(r"url\(['\"]?/static/fonts/([^'\")]+)", css)
    assert refs and all((STATIC / "fonts" / ref).is_file() for ref in refs)
    assert ".btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;min-height:40px;padding:8px 12px;white-space:nowrap;flex-shrink:0;" in css
    assert ".card-actions{flex-wrap:wrap;margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}" in css
    assert ".card-stack{display:flex;flex-direction:column}" in css
    assert ".card-stack>.card-body{flex:1;min-width:0;overflow-wrap:anywhere}" in css
    assert ".card-stack>.card-actions{margin-top:auto}" in css
    assert ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(340px,100%),1fr));gap:14px}" in css
    # Narrow-screen grid/card constraints prevent long activity text from causing horizontal overflow
    assert ".agent-card{position:relative;min-width:0;" in css
    assert ".agent-grid{grid-template-columns:minmax(0,1fr)}" in css
    assert ".agent-meta-grid{grid-template-columns:minmax(0,1fr)}" in css
    assert ".recent-main{width:100%}" in css
    # Old 5-column collapsible kanban CSS/JS must be removed
    for legacy in (".kanban.is-terminal-collapsed", "kanbanTerminalCollapsed", "kanbanTerminalLimit", "load-terminal"):
        assert legacy not in css + js
    # New 4-section workbench & independent task history page hooks
    assert 'data-tab="tasks"' in html and "工作台" in html
    assert 'data-tab="history"' in html and "任务历史" in html
    for token in (
        "overview-strip",
        "section-attention",
        "section-running",
        "section-recent",
        "section-empty",
        "agent-card",
        "recent-list",
        "btn-view-all-history",
        "renderHistory",
        "history-table",
        "history-sort-toggle",
        "data-history-status",
        "data-open-sub",
    ):
        assert token in css + js
    for hook in (
        'data-sync="${esc(p.id)}">同步镜像</button>',
        'data-test-check="${esc(p.id)}">预检测试</button>',
        'data-edit="${esc(p.id)}">编辑</button>',
        'data-del="${esc(p.id)}">删除</button>',
        'data-run-sched="${esc(s.id)}">立即运行</button>',
    ):
        assert hook in js
    assert '刷新 同步镜像' not in js
    assert '运行 立即运行' not in js
    for hook in ("/api/board", "mountTasksShell", "applyBoardSnapshot", "visibilitychange", "refreshDrawer({ silent: true })", "boardInFlight"):
        assert hook in js
    poll_start = js.index("async function refreshTasksBoard")
    poll_end = js.index("async function renderBots", poll_start)
    assert "await render()" not in js[poll_start:poll_end]
    try:
        subprocess.run(["node", "--check", str(STATIC / "app.js")], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        pass


def test_task_list_urls_and_http_contract(tmp_path: Path):
    """List/History URLs must use query delimiters and remain accepted by the API."""
    js_path = STATIC / "app.js"
    script = r'''
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("function buildTaskListUrl");
const end = source.indexOf("\nconst initialHash", start);
eval(source.slice(start, end));
const cases = [
  buildTaskListUrl({scope: "active", limit: 200, offset: 200}),
  buildTaskListUrl({scope: "terminal", limit: 5, sort: "finished_at", order: "desc"}),
  buildTaskListUrl({limit: 20, offset: 0, scope: "terminal", days: 7, sort: "finished_at", order: "asc"}),
  buildTaskListUrl({limit: 20, offset: 0, scope: "terminal", projectId: "demo", q: "fix bug", dateFrom: "2026-01-01", dateTo: "2026-12-31"}),
  buildTaskListUrl({limit: 20, offset: 0, status: "FAILED,CANCELLED", paged: 1})
];
for (const url of cases) {
  if (!url.startsWith("/api/tasks?")) throw new Error(url);
  if (!url.includes("paged=1")) throw new Error(url);
}
process.stdout.write(JSON.stringify(cases));
'''
    try:
        result = subprocess.run(["node", "-e", script, str(js_path)], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        return
    import json
    urls = json.loads(result.stdout)
    _, cfg = _write_temp_config(tmp_path)
    orch = Orchestrator(cfg, TaskStore(cfg.db_path), Notifier(cfg.feishu, enabled=False), runner=_DummyRunner(), registry=ProcessRegistry())
    handle = start_web_server(orch, ScheduleRunner(orch), host="127.0.0.1", port=0)
    try:
        for path in urls:
            with urlopen(handle.url + path, timeout=5) as response:
                assert response.status == 200
    finally:
        handle.stop()


def test_workbench_four_sections_and_history_page_in_node():
    """Exercise 4-section workbench, Agent task cards, and independent #/history page in Node."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

let currentHash = "#/tasks";
const window = {
  location: {
    search: "",
    get hash() { return currentHash; },
    set hash(v) { currentHash = v.startsWith("#") ? v : "#" + v; },
  },
};
const document = { activeElement: null, visibilityState: "visible" };
const storage = new Map();
const localStorage = { setItem(k, v) { storage.set(k, v); } };

const state = {
  tab: "tasks",
  projectFilter: "",
  taskRequest: 0,
  historyProject: "",
  historyStatus: "terminal",
  historyDays: "",
  historyDateFrom: "",
  historyDateTo: "",
  historyQuery: "",
  historyOrder: "desc",
  historyPage: 1,
  historyPageSize: 2,
  historyRequest: 0,
  projects: [{ id: "ai_factory", label: "AI Factory" }],
  drawerTaskId: null,
  drawerSub: "plan",
  boardVersion: "",
  boardScopeKey: "",
  activeTaskCount: 0,
  lastBoard: null,
  liveTickTimer: null,
};

const openedDrawers = [];
const openTaskDrawer = async (id, sub, opts) => { openedDrawers.push({ id, sub, opts, tab: state.tab, hash: currentHash }); };
const stopBoardPoll = () => {};
const scheduleBoardPoll = () => {};
const TAB_TITLES = { tasks: "工作台", history: "任务历史" };

eval(source.slice(source.indexOf("const STATUS_META"), source.indexOf("function parseHash")));
eval(source.slice(source.indexOf("function parseHash"), source.indexOf("\nconst initialHash")));
eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("function fmtTime("), source.indexOf("let toastTimer")));

const elements = new Map();
const current = { innerHTML: "", scrollTop: 0, get firstChild() { return this.innerHTML || null; } };
function $(selector) {
  if (selector === "#content") return current;
  if (selector === "#page-title") return { textContent: "" };
  const combined = current.innerHTML + [...elements.values()].map((e) => e.innerHTML || "").join("");
  if (selector.startsWith("#") && !combined.includes(`id="${selector.slice(1)}"`)) return null;
  if (!elements.has(selector)) {
    elements.set(selector, {
      dataset: {},
      innerHTML: "",
      value: "",
      classList: { contains: () => true, toggle() {} },
      focus() {},
    });
  }
  return elements.get(selector);
}
const $$ = () => [];

let boardResp = null;
const historyCalls = [];
let historyResponses = [];
async function api(url) {
  if (url.startsWith("/api/board?")) return boardResp;
  if (url.startsWith("/api/tasks?")) {
    historyCalls.push(url);
    return historyResponses.shift();
  }
  if (url === "/api/projects") return state.projects;
  throw new Error("unexpected api url: " + url);
}

eval(source.slice(source.indexOf("let renderLoadingTimer"), source.indexOf("function stopBoardPoll")));
eval(source.slice(source.indexOf("function navigateToHistory"), source.indexOf("function openNewTaskModal")));

(async () => {
  // 1. Empty workbench renders compact single-line empty bars for all 3 task sections
  boardResp = {
    version: "v-empty",
    counts: { PLANNING: 0, DEVELOPING: 0, AUDITING: 0, RELEASING: 0, AWAITING_GO: 0, NEEDS_USER: 0, DONE: 0, FAILED: 0, CANCELLED: 0 },
    active_tasks: 0,
    attention_tasks: 0,
    terminal_total: 0,
    project_count: 1,
    schedule_count: 2,
    projects: [{ id: "ai_factory", label: "AI Factory" }],
    active_items: [],
    recent_terminal: [],
  };
  await render();
  const emptyBody = $("#tasks-body").innerHTML;
  assert.ok($("#tasks-stats").innerHTML.includes("overview-strip"));
  assert.equal((emptyBody.match(/class="section-empty"/g) || []).length, 3);
  assert.ok(emptyBody.includes("当前无待处理任务"));
  assert.ok(emptyBody.includes("当前无正在运行的 Agent 任务"));
  assert.ok(emptyBody.includes("暂无最近结束的任务"));
  assert.ok(!emptyBody.includes("load-terminal"));

  // 2. Populated workbench: attention merges AWAITING_GO + NEEDS_USER, running shows 7 real elements, recent capped at 5, XSS escaped
  boardResp = {
    version: "v-full",
    counts: { DEVELOPING: 1, AWAITING_GO: 1, NEEDS_USER: 1, DONE: 4, FAILED: 2, CANCELLED: 1 },
    active_tasks: 1,
    attention_tasks: 2,
    terminal_total: 7,
    project_count: 1,
    schedule_count: 2,
    projects: [{ id: "ai_factory", label: "AI Factory" }],
    active_items: [
      {
        id: "DF-1216-001",
        display_title: "重构工作台 <script>alert(1)</script>",
        status: "AWAITING_GO",
        project_id: "ai_factory",
        tier: "L",
        tier_source: "model",
        tier_reason: "架构升级",
        current_stage: "plan",
        current_model: "gemini-4-carbon-high",
        current_activity: "方案已就绪，等待确认开工",
        last_activity_at: "2026-12-16T01:00:00Z",
        updated_at: "2026-12-16T01:00:00Z",
        elapsed_sec: 45,
        base_elapsed_sec: 45,
        live_started_at: null,
        total_tokens: 12000,
        non_cached_tokens: 4000,
        needs_intervention: true,
        intervention_reason: "待确认方案",
      },
      {
        id: "DF-1216-002",
        display_title: "解决分支冲突",
        status: "NEEDS_USER",
        project_id: "ai_factory",
        current_stage: "dev",
        current_model: "gpt-6.2-astra",
        current_activity: "合并队列 rebase 冲突",
        updated_at: "2026-12-16T01:05:00Z",
        elapsed_sec: 90,
        total_tokens: 8000,
        needs_intervention: true,
        intervention_reason: "合并冲突待处理",
      },
      {
        id: "DF-1216-003",
        display_title: "实现实时遥测上报",
        status: "DEVELOPING",
        project_id: "ai_factory",
        tier: "M",
        tier_source: "default",
        tier_reason: "默认 M",
        current_stage: "dev",
        current_step_label: "dev-r1",
        current_model: "gpt-6.2-astra",
        current_activity: "调用工具 pytest",
        last_activity_at: "2026-12-16T01:10:00Z",
        updated_at: "2026-12-16T01:10:00Z",
        elapsed_sec: 125,
        base_elapsed_sec: 100,
        live_started_at: "2026-12-16T01:09:35Z",
        total_tokens: 25400,
        non_cached_tokens: 9200,
        needs_intervention: false,
        intervention_reason: null,
      },
    ],
    // Provide 6 terminal items to verify frontend hard-caps recent section to 5
    recent_terminal: [1, 2, 3, 4, 5, 6].map((n) => ({
      id: `DF-1215-00${n}`,
      display_title: `历史任务 ${n}`,
      status: n === 2 ? "FAILED" : (n === 3 ? "CANCELLED" : "DONE"),
      project_id: "ai_factory",
      current_model: "gpt-6.2-astra",
      elapsed_sec: 30 * n,
      total_tokens: 5000 * n,
      finished_at: `2026-12-15T10:0${n}:00Z`,
      updated_at: `2026-12-15T10:0${n}:00Z`,
    })),
  };
  await applyBoardSnapshot(boardResp);
  const fullBody = $("#tasks-body").innerHTML;
  const attStart = fullBody.indexOf('id="section-attention"');
  const runStart = fullBody.indexOf('id="section-running"');
  const recStart = fullBody.indexOf('id="section-recent"');
  const attSlice = fullBody.slice(attStart, runStart);
  const runSlice = fullBody.slice(runStart, recStart);
  const recSlice = fullBody.slice(recStart);

  // Attention section has both AWAITING_GO and NEEDS_USER + intervention reasons + XSS escaped
  assert.ok(attSlice.includes("DF-1216-001") && attSlice.includes("DF-1216-002"));
  assert.ok(attSlice.includes("待确认方案") && attSlice.includes("合并冲突待处理"));
  assert.ok(!attSlice.includes("<script>alert(1)</script>"));
  assert.ok(attSlice.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));

  // Running section has real stage, model, activity, elapsed, tokens, plan & logs buttons, and NO fake % progress
  assert.ok(runSlice.includes("实现实时遥测上报"));
  assert.ok(runSlice.includes("代码开发") && runSlice.includes("gpt-6.2-astra"));
  assert.ok(runSlice.includes("调用工具 pytest"));
  assert.ok(runSlice.includes("2m 05s") && runSlice.includes("25.4K"));
  assert.ok(runSlice.includes('data-open-sub="plan"') && runSlice.includes('data-open-sub="logs"'));
  assert.ok(!runSlice.includes("progress-bar"));

  // Recent section capped strictly to 5 items (DF-1215-006 excluded) and links to history
  assert.ok(recSlice.includes("DF-1215-001") && recSlice.includes("DF-1215-005"));
  assert.ok(!recSlice.includes("DF-1215-006"));
  assert.ok(recSlice.includes("btn-view-all-history"));
  assert.ok(!recSlice.includes("load-terminal"));

  // 3. Navigate to History tab and test filters, search, sort, pagination clamp, and drawer hash preservation
  historyResponses = [
    {
      total: 3,
      items: [
        {
          id: "DF-1215-001",
          display_title: "历史成功任务 <img src=x>",
          status: "DONE",
          project_id: "ai_factory",
          current_stage: "release",
          current_model: "gpt-6.1-terra",
          elapsed_sec: 75,
          total_tokens: 18500,
          non_cached_tokens: 6100,
          pr_number: 88,
          pr_url: "https://github.com/RookieToExpert/AI_Factory/pull/88",
          finished_at: "2026-12-15T12:00:00Z",
          updated_at: "2026-12-15T12:00:00Z",
        },
        {
          id: "DF-1215-002",
          display_title: "历史失败任务",
          status: "FAILED",
          project_id: "ai_factory",
          current_stage: "dev",
          current_model: "gpt-6.2-astra",
          elapsed_sec: 42,
          total_tokens: 9000,
          non_cached_tokens: 3000,
          error_message: "测试失败",
          finished_at: "2026-12-15T11:00:00Z",
          updated_at: "2026-12-15T11:00:00Z",
        },
      ],
    },
  ];
  state.tab = "history";
  currentHash = "#/history";
  state.historyQuery = "历史";
  state.historyDays = "7";
  state.historyOrder = "asc";
  await render();
  assert.equal(historyCalls.length, 1);
  assert.ok(historyCalls[0].includes("scope=terminal"));
  assert.ok(historyCalls[0].includes("sort=finished_at"));
  assert.ok(historyCalls[0].includes("order=asc"));
  assert.ok(historyCalls[0].includes("days=7"));
  assert.ok(historyCalls[0].includes("q=%E5%8E%86%E5%8F%B2"));
  assert.ok(current.innerHTML.includes("history-table"));
  assert.ok(!current.innerHTML.includes("<img src=x>"));
  assert.ok(current.innerHTML.includes("&lt;img src=x&gt;"));
  assert.ok(current.innerHTML.includes('data-open-sub="tokens"'));
  assert.ok(current.innerHTML.includes('data-open-sub="logs"'));
  assert.ok(current.innerHTML.includes("#88"));
  assert.ok(current.innerHTML.includes("第 1 页，共 2 页 · 共 3 条"));

  // Sort toggle switches asc -> desc and re-fetches
  historyResponses = [{ total: 1, items: [] }, { total: 1, items: [{ id: "DF-1215-001", display_title: "T", status: "DONE", finished_at: "2026-12-15T12:00:00Z" }] }];
  state.historyPage = 5;
  await renderHistory(current);
  assert.equal(state.historyPage, 1);
  assert.ok(current.innerHTML.includes("DF-1215-001"));
})();
'''
    try:
        result = subprocess.run(["node", "-e", script, str(js_path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    except FileNotFoundError:
        return


def test_drawer_tabs_and_logs_layout_contract():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert ".sheet{height:100dvh}" in css
    assert ".drawer-header,.drawer-actions,.tabs,.subtabs{flex-shrink:0}" in css
    assert ".tabs,.subtabs{overflow-x:auto;overflow-y:hidden}" in css
    assert ".tabs button,.subtabs button{flex:0 0 auto}" in css
    assert ".sheet>.tabs{padding:0 16px;margin-bottom:0}" in css
    assert ".drawer-body{flex:1 1 0%;min-height:0;overflow:auto}" in css
    assert ".logs-panel{display:flex;flex-direction:column;height:100%;min-height:320px}" in css
    assert ".logs-panel>.toolbar{flex-shrink:0}" in css
    assert ".logs-panel>.terminal{flex:1 1 0%;min-height:280px;overflow:auto}" in css
    assert ".terminal,.diff-box{font-family:'IBM Plex Mono'" in css
    assert "<div class=\"logs-panel\">" in js
    assert '<div id="log-terminal" class="terminal">' in js


def test_markdown_renderer_and_agents_contract():
    js_path = STATIC / "app.js"
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    js = js_path.read_text(encoding="utf-8")
    assert "renderMarkdown(cur.repo_agents_md)" in js
    for token in ("renderInlineMarkdown", "md-table-wrap", "agents-md-view", "md-card-head", ".md-view blockquote", ".md-view .md-code"):
        assert token in js or token in css
    script = r'''
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("function esc");
const end = source.indexOf("\nfunction fmtTime", start);
eval(source.slice(start, end));
const markdown = renderMarkdown([
  "# Title", "", "#### Fourth level", "", "| Name | Value |", "| --- | :---: |", "| **A** | `B` |", "",
  "1. first", "2. second", "", "- third", "- fourth", "", "> quoted", "", "---", "",
  "```python", "<script>alert(1)</script>", "**literal** `code`", "```", "", "[unsafe](javascript:alert(1))", "",
  "inline `**safe**` and [safe](https://example.com) and [local](/docs)"
].join("\r\n"));
const required = ["<h2>Title</h2>", "<h5>Fourth level</h5>", "<div class=\"md-table-wrap\">", "<ol>", "<ul>", "<blockquote>", "<hr>", "<pre class=\"md-code\"><code>", "&lt;script&gt;", "<code>**safe**</code>", "href=\"#\"", "href=\"https://example.com\""];
for (const value of required) if (!markdown.includes(value)) throw new Error(`missing ${value}`);
if (markdown.includes("<script>") || markdown.includes("<strong>literal</strong>") || /href=["']javascript:/i.test(markdown)) throw new Error("unsafe markdown output");
'''
    try:
        subprocess.run(["node", "-e", script, str(js_path)], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        pass


def test_drawer_refresh_ignores_late_task_and_restores_own_draft():
    script = r'''
const assert = require("node:assert/strict");
const source = require("fs").readFileSync(process.argv[1], "utf8");
const state = {drawerRequest: 0, drawerDrafts: new Map(), drawerSub: "plan"};
const nodes = new Map();
function $(id) {
  if (!nodes.has(id)) nodes.set(id, {dataset: {}, value: ""});
  return nodes.get(id);
}
const $$ = () => [];
const esc = String, statusBadge = String, fmtTime = String;
const stopSSE = () => {}, renderDrawerBody = async () => {};
const withBusy = (_, action) => action();
const sent = [];
const sendTaskAction = (...args) => sent.push(args);
let respond;
const api = () => new Promise(resolve => { respond = resolve; });
eval(source.slice(source.indexOf("function drawerTaskSignature"), source.indexOf("async function sendTaskAction")));
async function show(id) {
  state.drawerTaskId = id;
  const refresh = refreshDrawer();
  respond({id, status: "NEEDS_USER"});
  await refresh;
}
(async () => {
  await show("A");
  $("#act-text").value = "draft A";
  $("#act-text").oninput();
  const late = refreshDrawer({silent: true});
  const resolveA = respond;
  await show("B");
  resolveA({id: "A", status: "NEEDS_USER", updated_at: "later"});
  await late;
  assert.match($("#drawer-title").innerHTML, /^B /);
  assert.equal($("#act-text").value, "");
  $("#act-retry").onclick();
  $("#act-text").value = "reply B";
  $("#act-text").oninput();
  $("#act-reply").onclick();
  assert.deepEqual(sent, [["B", "retry", "retry"], ["B", "reply", "reply B"]]);
  await show("A");
  assert.equal($("#act-text").value, "draft A");
})();
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_silent_refresh_initializes_and_reconnects_logs_on_open():
    script = r'''
const assert = require("node:assert/strict");
const source = require("fs").readFileSync(process.argv[1], "utf8");
const state = {drawerTaskId: null, drawerSub: "logs", drawerRequest: 0, drawerBodyRequest: 0};
const body = {innerHTML: ""};
const nodes = {"#drawer-body": body, "#drawer-actions": {dataset: {}}, "#drawer-meta": {}, "#drawer-title": {}};
function $(id) {
  if (body.innerHTML.includes('id="' + id.slice(1) + '"')) return nodes[id] ||= {};
  return nodes[id] || null;
}
const $$ = () => [];
const esc = String, statusBadge = String, fmtTime = String;
nodes["#drawer"] = {};
nodes["#drawer-backdrop"] = {classList: {add() {}, remove() {}}};
const openOverlay = () => {}, closeOverlay = () => {};
const renderDrawerActions = () => {};
const connections = [];
class EventSource {
  constructor(url) { connections.push(url); }
  close() { this.closed = true; }
}
const pending = [];
const api = () => new Promise((resolve, reject) => pending.push({resolve, reject}));
eval(source.slice(source.indexOf("function stopSSE"), source.indexOf("async function loadAuthAndChrome")));
eval(source.slice(source.indexOf("async function openTaskDrawer"), source.indexOf("function renderDrawerActions")));
eval(source.slice(source.indexOf("async function renderDrawerBody"), source.indexOf("\n}", source.indexOf("function connectLogSSE")) + 2));
(async () => {
  const first = openTaskDrawer("B", "logs", {syncHash: false});
  const poll = refreshDrawer({silent: true});
  const detail = {id: "B", status: "RUNNING", log_files: ["run.log"]};
  pending[1].resolve(detail);
  await poll;
  assert.ok($("#log-terminal"));
  assert.equal(typeof $("#log-file-sel").onchange, "function");
  pending[0].resolve(detail);
  await first;
  const stream = "/api/tasks/B/logs/stream?";
  assert.deepEqual(connections, [stream]);
  const original = state.sse;
  closeDrawer({syncUrl: false});
  assert.ok(original.closed);
  assert.ok($("#log-terminal"));

  const reopened = openTaskDrawer("B", "logs", {syncHash: false});
  const refresh = refreshDrawer({silent: true});
  pending[3].resolve(detail);
  await refresh;
  assert.deepEqual(connections, [stream, stream]);
  pending[2].resolve(detail);
  await reopened;
  assert.deepEqual(connections, [stream, stream]);
  assert.ok(!state.sse.closed);

  closeDrawer({syncUrl: false});
  const opening = openTaskDrawer("B", "logs", {syncHash: false});
  const failedPoll = refreshDrawer({silent: true});
  pending[5].reject(new Error("network interrupted"));
  await assert.rejects(failedPoll, /network interrupted/);
  pending[4].resolve(detail);
  await opening;
  assert.deepEqual(connections, [stream, stream, stream]);
  assert.ok(!state.sse.closed);

  closeDrawer({syncUrl: false});
  const nextOpen = openTaskDrawer("B", "logs", {syncHash: false});
  const nextPoll = refreshDrawer({silent: true});
  pending[6].reject(new Error("network interrupted"));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.drawerTaskId, "B");
  pending[7].resolve(detail);
  await Promise.all([nextOpen, nextPoll]);
  assert.deepEqual(connections, [stream, stream, stream, stream]);
  assert.ok(!state.sse.closed);

  closeDrawer({syncUrl: false});
  const eventsOpen = openTaskDrawer("B", "events", {syncHash: false});
  const eventsPoll = refreshDrawer({silent: true});
  pending[8].reject(new Error("network interrupted"));
  await new Promise(resolve => setImmediate(resolve));
  pending[9].resolve(detail);
  await Promise.all([eventsOpen, eventsPoll]);
  assert.equal(state.drawerTaskId, "B");
  assert.match(body.innerHTML, /暂无事件记录/);
  assert.doesNotMatch(body.innerHTML, /log-terminal/);
  assert.equal(state.sse, null);
})();
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_token_ui_views_and_deep_link_allowlists():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    # 1. Drawer has Token 明细 tab and single KNOWN_DRAWER_SUBS allowlist includes "tokens"
    assert 'data-sub="tokens"' in html
    assert 'const KNOWN_DRAWER_SUBS = new Set(["plan", "logs", "diff", "events", "tokens"])' in js
    assert "KNOWN_DRAWER_SUBS.has(" in js
    # 2. Old Models & System legacy counter columns are removed from app.js
    models_slice = js[js.index("async function renderModels"):js.index("/* ==================== BOOTSTRAP")]
    for old_col in ("启动次数", "满载次数", "同会话续跑", "切模型次数"):
        assert old_col not in models_slice
    # 3. New multi-perspective token analytics hooks exist
    for hook in ("/api/metrics/tokens", "data-token-days", "data-token-view", "data-top-task-id", "非缓存净 Tokens", "Prompt 缓存命中率"):
        assert hook in models_slice

    # 4. Node execution check for drawer `tokens` subtab and XSS escaping
    script = r'''
const assert = require("node:assert/strict");
const source = require("fs").readFileSync(process.argv[1], "utf8");
const state = {drawerTaskId: "T1", drawerSub: "tokens", drawerBodyRequest: 0, sse: null};
const body = {innerHTML: ""};
const nodes = {"#drawer-body": body};
const $ = (id) => nodes[id] || null;
const $$ = () => [];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const stopSSE = () => {};
const renderMarkdown = (s) => s;
const fmtTime = String;
eval(source.slice(source.indexOf("async function renderDrawerBody"), source.indexOf("\n}", source.indexOf("function connectLogSSE")) + 2));
(async () => {
  await renderDrawerBody({
    id: "T1",
    request_text: "test",
    token_usage: {
      has_estimated: true,
      totals: {
        calls: 2, input_tokens: 100000, uncached_input_tokens: 15000, cached_input_tokens: 85000,
        cache_write_tokens: 0, output_tokens: 5000, reasoning_tokens: 1200,
        total_tokens: 105000, non_cached_tokens: 20000, duration_sec: 32.5, cache_hit_rate: 0.85,
      },
      by_stage: [
        {stage: "plan", calls: 1, total_tokens: 55000, non_cached_tokens: 10000, cache_hit_rate: 0.9, output_tokens: 2000, reasoning_tokens: 500, duration_sec: 12.0, share_pct: 52.4},
        {stage: "dev", calls: 1, total_tokens: 50000, non_cached_tokens: 10000, cache_hit_rate: 0.8, output_tokens: 3000, reasoning_tokens: 700, duration_sec: 20.5, share_pct: 47.6},
      ],
      steps: [
        {stage: "plan", step_label: "plan", cli: "agy", model: "<script>alert(1)</script>", effort: "high", total_tokens: 55000, non_cached_tokens: 10000, cached_input_tokens: 45000, cache_hit_rate: 0.9, output_tokens: 2000, reasoning_tokens: 500, duration_sec: 12.0, status: "ok", source: "live", estimated: false},
        {stage: "dev", step_label: "dev-r1", cli: "codex", model: "gpt-6.2-astra", effort: "high", total_tokens: 50000, non_cached_tokens: 10000, cached_input_tokens: 40000, cache_hit_rate: 0.8, output_tokens: 3000, reasoning_tokens: 700, duration_sec: 20.5, status: "ok", source: "backfill_estimated", estimated: true},
      ],
    },
  });
  assert.ok(body.innerHTML.includes("105.0K"));
  assert.ok(body.innerHTML.includes("20.0K"));
  assert.ok(body.innerHTML.includes("估算"));
  assert.ok(!body.innerHTML.includes("<script>alert(1)</script>"));
  assert.ok(body.innerHTML.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
})();
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_models_top_task_drawer_preserves_tab_and_cross_tab_hashchange_renders():
    """Opening/switching/closing task drawer from Models must keep state.tab/hash intact."""
    script = r'''
const assert = require("node:assert/strict");
const source = require("fs").readFileSync(process.argv[1], "utf8");

let currentUrl = new URL("http://localhost:8787/#/models");
const hashListeners = [];
const window = {
  location: {
    get href() { return currentUrl.href; },
    get hash() { return currentUrl.hash; },
    set hash(v) {
      const next = v ? (v.startsWith("#") ? v : "#" + v) : "";
      if (currentUrl.hash === next) return;
      currentUrl.hash = next;
      for (const fn of hashListeners) fn();
    },
  },
  history: {
    replaceState(_state, _title, url) {
      currentUrl = new URL(url.href || String(url), currentUrl.href);
    },
  },
  addEventListener(name, fn) {
    if (name === "hashchange") hashListeners.push(fn);
  },
};
const document = { visibilityState: "visible" };

const state = {
  tab: "models",
  drawerTaskId: null,
  drawerSub: "plan",
  drawerRequest: 0,
  drawerRenderRequest: 0,
  drawerPendingPolls: new Set(),
  drawerDrafts: new Map(),
  drawerSignature: "",
  drawerEventId: 0,
  selectedLogFile: "",
  sse: null,
  boardInFlight: false,
  boardSeq: 0,
  boardScopeKey: "",
  boardVersion: "",
  projectFilter: "",
  auth: { authenticated: true },
};

const drawerClasses = new Set(["hidden"]);
const drawerEl = {
  id: "drawer",
  classList: {
    add(c) { drawerClasses.add(c); },
    remove(c) { drawerClasses.delete(c); },
    contains(c) { return drawerClasses.has(c); },
  },
};
const backdropClasses = new Set(["hidden"]);
const backdropEl = {
  classList: {
    add(c) { backdropClasses.add(c); },
    remove(c) { backdropClasses.delete(c); },
  },
};
const contentEl = { innerHTML: '<div id="models-view">models</div>' };
const nodes = {
  "#drawer": drawerEl,
  "#drawer-backdrop": backdropEl,
  "#drawer-actions": { dataset: {}, innerHTML: "" },
  "#drawer-title": { textContent: "", innerHTML: "" },
  "#drawer-meta": { textContent: "", innerHTML: "" },
  "#drawer-body": { textContent: "", innerHTML: "", scrollTop: 0 },
  "#content": contentEl,
};
const tabButtons = ["plan", "logs", "diff", "events", "tokens"].map((sub) => {
  const cls = new Set();
  return {
    dataset: { sub },
    onclick: null,
    onkeydown: null,
    attrs: {},
    classList: { toggle(c, force) { if (force) cls.add(c); else cls.delete(c); } },
    setAttribute(k, v) { this.attrs[k] = v; },
  };
});

const $ = (sel) => nodes[sel] || null;
const $$ = (sel) => (sel === "#drawer-tabs button" ? tabButtons : []);
const esc = String;
const statusBadge = String;
const fmtTime = String;
const overlayStack = [];
const openOverlay = (el) => {
  if (!overlayStack.some((e) => e.el === el)) overlayStack.push({ el });
  el.classList.remove("hidden");
};
const closeOverlay = (el) => {
  const idx = overlayStack.findIndex((e) => e.el === el);
  if (idx >= 0) overlayStack.splice(idx, 1);
  el.classList.add("hidden");
};
const renderDrawerActions = () => {};
const drawerBodyCalls = [];
const renderDrawerBody = async (task) => { drawerBodyCalls.push(`${task.id}:${state.drawerSub}`); };
const scheduleBoardPoll = () => {};
const renderTabs = [];
const render = async () => { renderTabs.push(state.tab); };
const apiCalls = [];
const api = async (url) => {
  apiCalls.push(url);
  if (url.startsWith("/api/tasks/")) {
    const id = decodeURIComponent(url.slice("/api/tasks/".length));
    return { id, status: "DONE", updated_at: "2026-12-15T00:00:00Z", rework_count: 0 };
  }
  throw new Error("unexpected api call: " + url);
};
const toast = () => {};

eval(source.slice(source.indexOf("function parseHash"), source.indexOf("function buildTaskListUrl")));
eval(source.slice(source.indexOf("function stopSSE"), source.indexOf("async function loadAuthAndChrome")));
eval(source.slice(source.indexOf("async function refreshTasksBoard"), source.indexOf('document.addEventListener("visibilitychange"')));
eval(source.slice(source.indexOf("async function openTaskDrawer"), source.indexOf("function renderDrawerActions")));
const hashStart = source.indexOf("function handleHashChange");
eval(source.slice(hashStart, source.indexOf("applyTheme();", hashStart)));
assert.equal(hashListeners.length, 1);

(async () => {
  // 1. Open drawer from Models tab (e.g. Top 10 task row) -> hash and tab must stay on models.
  await openTaskDrawer("T-TOP-1", "tokens");
  assert.equal(state.tab, "models");
  assert.equal(window.location.hash, "#/models");
  assert.equal(state.drawerTaskId, "T-TOP-1");
  assert.equal(state.drawerSub, "tokens");
  assert.equal(renderTabs.length, 0);

  // 2. Switch drawer subtab while on Models -> must not rewrite hash to #/tasks/... or mutate state.tab.
  const planBtn = tabButtons.find((b) => b.dataset.sub === "plan");
  planBtn.onclick();
  assert.equal(state.tab, "models");
  assert.equal(state.drawerSub, "plan");
  assert.equal(window.location.hash, "#/models");
  assert.equal(drawerBodyCalls.at(-1), "T-TOP-1:plan");

  // 3. Focus/visibility poll while on Models must be a no-op and leave #content intact.
  await refreshTasksBoard(true);
  assert.equal(contentEl.innerHTML, '<div id="models-view">models</div>');
  assert.ok(!apiCalls.some((u) => u.startsWith("/api/board")));

  // 4. Close drawer from Models -> keeps #/models hash and state.tab === "models".
  closeDrawer();
  assert.equal(state.drawerTaskId, null);
  assert.equal(state.tab, "models");
  assert.equal(window.location.hash, "#/models");
  await refreshTasksBoard(true);
  assert.equal(contentEl.innerHTML, '<div id="models-view">models</div>');
  assert.ok(!apiCalls.some((u) => u.startsWith("/api/board")));

  // 5. Cross-tab hashchange (#/models -> #/tasks/T-DEEP/tokens) must render() tasks tab and open drawer.
  window.location.hash = "#/tasks/T-DEEP/tokens";
  await new Promise((r) => setImmediate(r));
  assert.equal(state.tab, "tasks");
  assert.deepEqual(renderTabs, ["tasks"]);
  assert.equal(state.drawerTaskId, "T-DEEP");
  assert.equal(state.drawerSub, "tokens");

  // 6. On Tasks tab, switching drawer subtab updates hash without extra render(), and closing clears hash.
  const logsBtn = tabButtons.find((b) => b.dataset.sub === "logs");
  logsBtn.onclick();
  assert.equal(window.location.hash, "#/tasks/T-DEEP/logs");
  assert.deepEqual(renderTabs, ["tasks"]);
  closeDrawer();
  assert.equal(window.location.hash, "");
  assert.equal(state.tab, "tasks");

  // 7. On History tab (#/history), opening/switching/closing drawer keeps #/history intact.
  window.location.hash = "#/history";
  await new Promise((r) => setImmediate(r));
  assert.equal(state.tab, "history");
  await openTaskDrawer("T-HIST-1", "logs");
  assert.equal(state.tab, "history");
  assert.equal(window.location.hash, "#/history");
  assert.equal(state.drawerTaskId, "T-HIST-1");
  assert.equal(state.drawerSub, "logs");
  const tokBtn = tabButtons.find((b) => b.dataset.sub === "tokens");
  tokBtn.onclick();
  assert.equal(state.tab, "history");
  assert.equal(window.location.hash, "#/history");
  assert.equal(drawerBodyCalls.at(-1), "T-HIST-1:tokens");
  closeDrawer();
  assert.equal(state.tab, "history");
  assert.equal(window.location.hash, "#/history");
})();
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_github_issues_ui_hooks_and_safe_link_rendering():
    js_path = STATIC / "app.js"
    js = js_path.read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    for hook in (
        "data-sync-issues",
        "data-resync-issues",
        "data-resync-task",
        "/sync-issues",
        "/resync-issue",
        "gi_enabled",
        "gi_labels",
        "gi_title_prefix",
        "gi_comment_on_issue",
        "issue-link",
        "drawer-terminal-bar",
    ):
        assert hook in js or hook in css

    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
eval(source.slice(source.indexOf("const STATUS_META"), source.indexOf("function parseHash")));
eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("function fmtTime("), source.indexOf("let toastTimer")));
eval(source.slice(source.indexOf("function boardTasksHtml("), source.indexOf("function bindTaskCards")));

const html = boardTasksHtml(
  [
    {
      id: "DF-1216-101",
      display_title: "Safe issue",
      status: "AWAITING_GO",
      project_id: "ai_factory",
      issue_number: 42,
      issue_url: "https://github.com/RookieToExpert/AI_Factory/issues/42",
      updated_at: "2026-12-16T01:00:00Z",
    },
    {
      id: "DF-1216-102",
      display_title: "Unsafe url issue",
      status: "AWAITING_GO",
      project_id: "ai_factory",
      issue_number: 43,
      issue_url: "javascript:alert(1)",
      updated_at: "2026-12-16T01:00:00Z",
    },
  ],
  [
    {
      id: "DF-1216-103",
      display_title: "Cancelled <script>xss</script> issue",
      status: "CANCELLED",
      project_id: "ai_factory",
      issue_number: 44,
      issue_url: "https://github.com/RookieToExpert/AI_Factory/issues/44",
      can_resync_issue: true,
      finished_at: "2026-12-16T01:05:00Z",
    },
    {
      id: "DF-1216-104",
      display_title: "Done issue",
      status: "DONE",
      project_id: "ai_factory",
      issue_number: 45,
      can_resync_issue: false,
      finished_at: "2026-12-16T01:06:00Z",
    },
  ],
  2
);
assert.ok(html.includes('href="https://github.com/RookieToExpert/AI_Factory/issues/42"'));
assert.ok(html.includes("Issue #42"));
assert.ok(html.includes("Issue #43"));
assert.ok(!html.includes("javascript:alert(1)"));
assert.ok(html.includes('data-resync-task="DF-1216-103"'));
assert.ok(!html.includes('data-resync-task="DF-1216-104"'));
assert.ok(!html.includes("<script>xss</script>"));
assert.ok(html.includes("&lt;script&gt;xss&lt;/script&gt;"));

// Verify drawer terminal action renders resync button only when can_resync_issue=true and escapes error_message
const box = { innerHTML: "" };
const btnStub = {};
const $ = (sel) => (sel === "#drawer-actions" ? box : (sel === "#act-resync-issue" ? btnStub : null));
const withBusy = (_btn, fn) => fn();
const resyncTaskIssue = () => {};
eval(source.slice(source.indexOf("function renderDrawerActions("), source.indexOf("async function resyncTaskIssue(")));

renderDrawerActions({
  id: "DF-1216-103",
  status: "CANCELLED",
  issue_number: 44,
  can_resync_issue: true,
  error_message: "<img src=x onerror=alert(1)>",
});
assert.ok(box.innerHTML.includes('id="act-resync-issue"'));
assert.ok(box.innerHTML.includes("重新同步 Issue #44"));
assert.ok(!box.innerHTML.includes("<img src=x"));
assert.ok(box.innerHTML.includes("&lt;img src=x"));

renderDrawerActions({
  id: "DF-1216-104",
  status: "DONE",
  issue_number: 45,
  can_resync_issue: false,
  error_message: "",
});
assert.ok(!box.innerHTML.includes('id="act-resync-issue"'));
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_queued_status_rendering_and_drawer_actions_in_node():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert ".agent-card[data-status=QUEUED]:before{background:var(--idle)}" in css

    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
eval(source.slice(source.indexOf("const STATUS_META"), source.indexOf("function parseHash")));
eval(source.slice(source.indexOf("function esc("), source.indexOf("let toastTimer")));
eval(source.slice(source.indexOf("function boardStatsHtml("), source.indexOf("function bindTaskCards")));

// 1. Overview stats show queued count only when queued_tasks > 0
const statsNoQueue = boardStatsHtml({
  counts: { PLANNING: 1, DEVELOPING: 0, AUDITING: 0, RELEASING: 0, QUEUED: 0 },
  active_tasks: 1,
  queued_tasks: 0,
  attention_tasks: 0,
  project_count: 1,
  schedule_count: 0,
});
assert.ok(!statsNoQueue.includes("排队 "));
const statsWithQueue = boardStatsHtml({
  counts: { PLANNING: 2, DEVELOPING: 0, AUDITING: 0, RELEASING: 0, QUEUED: 3 },
  active_tasks: 2,
  queued_tasks: 3,
  attention_tasks: 0,
  project_count: 1,
  schedule_count: 0,
});
assert.ok(statsWithQueue.includes("排队 3 · 规划 2"));

// 2. Workbench keeps 3 sections and renders RUNNING before FIFO QUEUED inside #section-running
const html = boardTasksHtml(
  [
    {
      id: "DF-1216-202",
      display_title: "Queued second",
      status: "QUEUED",
      project_id: "ai_factory",
      current_stage: "queued",
      current_activity: "排队等待规划并发槽位",
      created_at: "2026-12-16T01:02:00Z",
      updated_at: "2026-12-16T01:02:00Z",
    },
    {
      id: "DF-1216-200",
      display_title: "Running planner",
      status: "PLANNING",
      project_id: "ai_factory",
      current_stage: "plan",
      current_model: "model-x",
      current_activity: "同步代码镜像",
      created_at: "2026-12-16T01:00:00Z",
      updated_at: "2026-12-16T01:00:00Z",
    },
    {
      id: "DF-1216-201",
      display_title: "Queued first",
      status: "QUEUED",
      project_id: "ai_factory",
      current_stage: "queued",
      current_activity: "排队等待规划并发槽位",
      created_at: "2026-12-16T01:01:00Z",
      updated_at: "2026-12-16T01:01:00Z",
    },
  ],
  [],
  0
);
assert.ok(html.includes('id="section-attention"'));
assert.ok(html.includes('id="section-running"'));
assert.ok(html.includes('id="section-recent"'));
assert.ok(html.includes('data-status="QUEUED"'));
assert.ok(html.includes("排队中"));
assert.ok(html.includes("排队待规划"));
assert.ok(html.includes("等待槽位"));
assert.ok(html.indexOf("DF-1216-200") < html.indexOf("DF-1216-201"));
assert.ok(html.indexOf("DF-1216-201") < html.indexOf("DF-1216-202"));

// 3. Drawer actions for QUEUED expose cancel button
const box = { innerHTML: "" };
const cancelBtn = {};
const $ = (sel) => (sel === "#drawer-actions" ? box : (sel === "#act-cancel" ? cancelBtn : null));
const withBusy = (_btn, fn) => fn();
const confirmDialog = async () => true;
const sendTaskAction = () => {};
eval(source.slice(source.indexOf("function renderDrawerActions("), source.indexOf("async function resyncTaskIssue(")));
renderDrawerActions({ id: "DF-1216-201", status: "QUEUED" });
assert.ok(box.innerHTML.includes('id="act-cancel"'));
assert.ok(box.innerHTML.includes("取消排队"));
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_release_designer_ui_helpers_blockers_xss_and_confirm_overwrite_in_node():
    """Verify blocker disabling, XSS escaping, Diff highlighting, and unsaved manual edit confirmation in Node."""
    js_path = STATIC / "app.js"
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert ".tok-dot[data-stage=release_design]" in css
    assert ".tok-bar-seg[data-stage=release_design]" in css
    assert ".rd-panel" in css

    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("const STAGE_LABELS"), source.indexOf("function fmtTokens")).replace("const STAGE_LABELS", "var STAGE_LABELS"));
eval(source.slice(source.indexOf("function hasReleaseDesignBlockers("), source.indexOf("function openProjectModal(")));

assert.equal(stageLabel("release_design"), "发布方案起草");
assert.equal(STAGE_LABELS.release_design, "发布方案起草");

// 1. Blocker or null draft disables Apply
assert.equal(canApplyReleaseDraft({ draft: null, findings: [] }), false);
assert.equal(
  canApplyReleaseDraft({
    draft: { default: "a", recipes: { a: { type: "none" } } },
    findings: [{ severity: "blocker", message: "blocked" }],
  }),
  false
);
assert.equal(hasReleaseDesignBlockers([{ severity: "blocker", message: "x" }]), true);
assert.equal(hasReleaseDesignBlockers([{ severity: "warning", message: "w" }]), false);

// 2. Render diff highlights + findings + questions with strict HTML escaping (XSS-safe)
const html = renderReleaseDesignResult({
  hasResult: true,
  draft: { default: "rel", recipes: { rel: { type: "github_workflow", workflow: "release.yml", irreversible: true } } },
  findings: [
    { severity: "warning", recipe: "<img src=x onerror=1>", message: "自动补齐 <script>alert(1)</script>" },
  ],
  questions: ["请确认 <b>tag</b> 格式"],
  diff: {
    added: ["rel"],
    modified: [],
    removed: [],
    default_changed: { before: "merge_only", after: "rel" },
    highlights: [
      { recipe: "rel", change: "added", field: "workflow", before: null, after: "release.yml" },
      { recipe: "rel", change: "added", field: "irreversible", before: null, after: true },
      { recipe: "rel", change: "added", field: "ssh_host", before: null, after: "ops@host" },
      { recipe: "rel", change: "added", field: "commands", before: null, after: [["make", "deploy"]] },
    ],
    unified_diff: "--- current\n+++ draft\n+  \"workflow\": \"release.yml\"",
  },
});
assert.ok(!html.includes("<script>"));
assert.ok(!html.includes("<img src=x"));
assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
assert.ok(html.includes("&lt;b&gt;tag&lt;/b&gt;"));
assert.ok(html.includes("release.yml"));
assert.ok(html.includes("不可撤回"));
assert.ok(html.includes("主机"));
assert.ok(html.includes("命令"));

// 3. Apply fills textarea only (no HTTP) and triggers confirmDialog if textarea has unsaved manual edits
(async () => {
  const serverRel = { default: "merge_only", recipes: { merge_only: { type: "none" } } };
  const goodDraft = {
    hasResult: true,
    draft: { default: "merge_only", recipes: { merge_only: { type: "none" }, tag_rel: { type: "github_workflow", workflow: "release.yml" } } },
    findings: [{ severity: "warning", message: "warn only" }],
    questions: [],
  };
  let confirmCount = 0;
  const textarea = { value: JSON.stringify(serverRel, null, 2) };
  // Clean textarea -> no confirm needed, fills formatted JSON
  const ok1 = await applyReleaseDraftToForm({
    draftState: goodDraft,
    textarea,
    serverRelease: serverRel,
    hasExplicitRelease: true,
    confirmFn: async () => { confirmCount += 1; return true; },
  });
  assert.equal(ok1, true);
  assert.equal(confirmCount, 0);
  assert.deepEqual(JSON.parse(textarea.value), goodDraft.draft);

  // Unsaved manual edit -> confirmFn returns false -> preserves manual edit
  textarea.value = '{"default":"manual","recipes":{"manual":{"type":"none"}}}';
  const ok2 = await applyReleaseDraftToForm({
    draftState: goodDraft,
    textarea,
    serverRelease: serverRel,
    hasExplicitRelease: true,
    confirmFn: async () => { confirmCount += 1; return false; },
  });
  assert.equal(ok2, false);
  assert.equal(confirmCount, 1);
  assert.ok(textarea.value.includes("manual"));

  // Unsaved manual edit -> confirmFn returns true -> overwrites with draft JSON
  const ok3 = await applyReleaseDraftToForm({
    draftState: goodDraft,
    textarea,
    serverRelease: serverRel,
    hasExplicitRelease: true,
    confirmFn: async () => { confirmCount += 1; return true; },
  });
  assert.equal(ok3, true);
  assert.equal(confirmCount, 2);
  assert.deepEqual(JSON.parse(textarea.value), goodDraft.draft);

  // Blocked draft -> refuses to apply
  const ok4 = await applyReleaseDraftToForm({
    draftState: { ...goodDraft, findings: [{ severity: "blocker", message: "stop" }] },
    textarea,
    serverRelease: serverRel,
    hasExplicitRelease: true,
    confirmFn: async () => true,
  });
  assert.equal(ok4, false);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)
    js_src = js_path.read_text(encoding="utf-8")
    assert "if (submitBtn) submitBtn.disabled = blocked;" in js_src
    assert "if (applyBtn) applyBtn.disabled = !canApplyReleaseDraft(draftState);" in js_src
    assert "/api/projects/${encodeURIComponent(p.id)}/release/draft" in js_src


def test_schedule_and_role_forms_do_not_reference_project_draft_state_in_node():
    """Regression: saving schedules or role models must not touch openProjectModal's draftState."""
    js_path = STATIC / "app.js"
    js_src = js_path.read_text(encoding="utf-8")

    sched_start = js_src.index("function openScheduleModal(")
    models_start = js_src.index("async function renderModels(")
    bootstrap_start = js_src.index("function bindGlobalEvents(")
    sched_src = js_src[sched_start:models_start]
    models_src = js_src[models_start:bootstrap_start]
    for fn_name, snippet in (("openScheduleModal", sched_src), ("renderModels", models_src)):
        assert "draftState" not in snippet, f"{fn_name} must not reference draftState"
        assert "hasReleaseDesignBlockers" not in snippet, f"{fn_name} must not reference hasReleaseDesignBlockers"

    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("const STAGE_LABELS"), source.indexOf("function fmtTokens")).replace("const STAGE_LABELS", "var STAGE_LABELS"));
eval(source.slice(source.indexOf("function fmtTokens("), source.indexOf("function fmtDuration(")));
eval(source.slice(source.indexOf("function fmtTime("), source.indexOf("let toastTimer")));

const apiCalls = [];
const toasts = [];
let modalClosed = false;
let rendered = 0;

const state = { projects: [{ id: "ai_factory", label: "AI Factory" }], tokenDays: "all", tokenView: "model", tab: "models" };
const localStorage = { setItem() {} };
const toast = (msg, kind) => toasts.push({ msg, kind });
const closeModal = () => { modalClosed = true; };
const render = () => { rendered += 1; };
const withBusy = (_btn, fn) => fn();
const confirmDialog = async () => true;
const openTaskDrawer = () => {};
const STATUS_META = { DONE: { label: "已完成" } };

let modalCallback = null;
function openModal(_title, _html, onMount) {
  modalCallback = onMount;
}

async function api(url, opts = {}) {
  apiCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
  if (url === "/api/roles") {
    return {
      dev: {
        cli: "codex",
        model: "gpt-5",
        effort: "high",
        timeout_sec: 1200,
        idle_timeout_sec: 300,
        heartbeat_sec: 180,
        fallback: [],
      },
    };
  }
  if (url.startsWith("/api/metrics/tokens")) {
    return { days: "all", summary: {}, by_model: [], by_stage: [], by_project: [], top_tasks: [], has_estimated: false };
  }
  if (url === "/api/metrics/tiers") return {};
  if (url === "/api/bots") {
    return [
      { id: "dev", name: "Dev Bot", cli: "codex", model: "gpt-5", effort: "high", mode: "workspace_write", fallback: [] },
    ];
  }
  if (url === "/api/overview") return { active_processes: 0, worktree_count: 0 };
  return { ok: true };
}

const KNOWN_TABS = new Set(["tasks", "history", "projects", "bots", "workflows", "memory", "schedules", "models"]);
const window = { location: { hash: "#/models" } };
const overlayStack = [];
const formatAccessLabel = (m) => m;
eval(source.slice(source.indexOf("async function renderBots("), source.indexOf("function openBotModal(")));
eval(source.slice(source.indexOf("function navigateToTab("), source.indexOf("function navigateToHistory(")));
eval(source.slice(source.indexOf("function openScheduleModal("), source.indexOf("function bindGlobalEvents(")));

(async () => {
  // 1. Submit openScheduleModal form without any draftState in scope (and verify preset round-trip)
  openScheduleModal(null);
  assert.equal(typeof modalCallback, "function");
  const schedForm = {
    name: { value: "每日巡检" },
    project_id: { value: "ai_factory" },
    cron_expr: { value: "0 9 * * *" },
    mode: { value: "inspect" },
    preset: { value: "heavy" },
    prompt: { value: "检查状态" },
    querySelector: () => ({}),
  };
  const cancelBtn = {};
  modalCallback({
    querySelector: (sel) => (sel === "#sched-form" ? schedForm : sel === "#sched-cancel" ? cancelBtn : null),
    querySelectorAll: () => [],
  });
  await schedForm.onsubmit({ preventDefault() {} });
  assert.equal(modalClosed, true);
  const schedPost = apiCalls.find((c) => c.url === "/api/schedules" && c.method === "POST");
  assert.ok(schedPost, "Expected POST /api/schedules");
  assert.equal(schedPost.body.preset, "heavy");

  // 2. renderModels renders read-only summary cards with data-goto-bot, single-path navigates to bots,
  // fetches /api/bots exactly once even when state.bots was cold, and opens target bot modal.
  const cleanBtn = {};
  const addBotBtn = {};
  const gotoBtn = { dataset: { gotoBot: "dev" }, onclick: null };
  let openedBot = null;
  let hashTarget = null;
  const botsContainer = { innerHTML: "" };
  let hashChangePromise = null;
  state.bots = [];
  state.pendingEditBotId = null;
  globalThis.stopBoardPoll = () => {};
  globalThis.stopLiveTicker = () => {};
  globalThis.setHash = (h) => {
    hashTarget = h;
    window.location.hash = `#/${h}`;
    // Simulate real browser hashchange -> handleHashChange -> render -> renderBots
    rendered += 1;
    hashChangePromise = renderBots(botsContainer);
  };
  globalThis.openBotModal = (b) => { openedBot = b; };
  globalThis.$ = (sel) => (sel === "#btn-clean-wt" ? cleanBtn : sel === "#btn-add-bot" ? addBotBtn : null);
  globalThis.$$ = (sel) => (sel === "[data-goto-bot]" ? [gotoBtn] : []);
  const container = { innerHTML: "" };
  await renderModels(container);
  assert.ok(!container.innerHTML.includes("4 角色模型链热配置"));
  assert.ok(!container.innerHTML.includes("role-form"));
  assert.ok(container.innerHTML.includes('data-goto-bot="dev"'));
  assert.ok(container.innerHTML.includes("前往 Bot 中心编辑"));
  assert.ok(!apiCalls.some((c) => c.url.startsWith("/api/roles/") && c.method === "PUT"));
  assert.equal(typeof gotoBtn.onclick, "function");
  gotoBtn.onclick();
  assert.ok(hashChangePromise, "Expected hashchange renderBots");
  await hashChangePromise;
  assert.equal(state.tab, "bots");
  assert.equal(hashTarget, "bots");
  assert.equal(state.pendingEditBotId, null);
  assert.equal(openedBot && openedBot.id, "dev");
  assert.equal(apiCalls.filter((c) => c.url === "/api/bots").length, 1);
  assert.equal(rendered, 2);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_backdrop_dismiss_prevents_drag_selection_close_in_node():
    """Dragging text out of modal/drawer onto backdrop must not dismiss overlays, while direct clicks, X, and Esc still do."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

function makeNode(id) {
  const listeners = new Map();
  return {
    id,
    onclick: null,
    onsubmit: null,
    addEventListener(type, fn, capture = false) {
      const key = `${type}:${Boolean(capture)}`;
      if (!listeners.has(key)) listeners.set(key, []);
      listeners.get(key).push(fn);
    },
    removeEventListener(type, fn, capture = false) {
      const key = `${type}:${Boolean(capture)}`;
      const list = listeners.get(key);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatch(type, event = {}, capture = false) {
      const key = `${type}:${Boolean(capture)}`;
      const list = [...(listeners.get(key) || [])];
      for (const fn of list) fn(event);
    },
  };
}

const document = makeNode("document");
const windowListeners = new Map();
const window = {
  PointerEvent: function PointerEvent() {},
  addEventListener(type, fn) {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(fn);
  },
  dispatch(type, event) {
    for (const fn of [...(windowListeners.get(type) || [])]) fn(event);
  },
};

const nodes = {
  "#btn-refresh": makeNode("btn-refresh"),
  "#btn-theme": makeNode("btn-theme"),
  "#btn-logout": makeNode("btn-logout"),
  "#drawer-close": makeNode("drawer-close"),
  "#drawer-backdrop": makeNode("drawer-backdrop"),
  "#modal-close": makeNode("modal-close"),
  "#modal-backdrop": makeNode("modal-backdrop"),
  "#login-form": makeNode("login-form"),
};
const $ = (sel) => nodes[sel] || null;
const $$ = () => [];

const modalCalls = [];
const drawerCalls = [];
let topOverlayClosed = 0;
const closeModal = (...args) => modalCalls.push(args);
const closeDrawer = (...args) => drawerCalls.push(args);
const closeTopOverlay = () => { topOverlayClosed += 1; return true; };
const overlayStack = [];
const FOCUSABLE = "button,input";
const state = { tab: "tasks", theme: "dark", auth: {} };
const localStorage = { setItem() {} };
const stopBoardPoll = () => {};
const setHash = () => {};
const render = () => {};
const withBusy = (_btn, fn) => fn();
const applyTheme = () => {};
const api = async () => ({});
const showLogin = () => {};
const hideLogin = () => {};
const loadAuthAndChrome = async () => true;
const toast = () => {};

eval(source.slice(source.indexOf("function bindBackdropDismiss("), source.indexOf("function stopSSE(")));
eval(source.slice(source.indexOf("function bindGlobalEvents("), source.indexOf("function handleHashChange(")));

bindGlobalEvents();

const modalBackdrop = nodes["#modal-backdrop"];
const drawerBackdrop = nodes["#drawer-backdrop"];
const modalDialog = makeNode("dialog");
const modalInput = makeNode("input");
const modalTextarea = makeNode("textarea");
const drawerPanel = makeNode("drawer");

function firePointerGesture(downTarget, upTarget, clickTarget, opts = {}) {
  const downEvt = { target: downTarget, button: opts.button ?? 0, isPrimary: opts.isPrimary ?? true };
  document.dispatch("pointerdown", downEvt, true);
  if (opts.cancel) {
    document.dispatch("pointercancel", { target: downTarget }, true);
  } else {
    const upEvt = { target: upTarget, button: opts.upButton ?? opts.button ?? 0, isPrimary: opts.isPrimary ?? true };
    document.dispatch("pointerup", upEvt, true);
  }
  if (clickTarget) {
    clickTarget.dispatch("click", { target: clickTarget }, false);
  }
}

// (1) Drag-select from <input> and <textarea> inside modal to #modal-backdrop -> must NOT closeModal
firePointerGesture(modalInput, modalBackdrop, modalBackdrop);
firePointerGesture(modalTextarea, modalBackdrop, modalBackdrop);
assert.equal(modalCalls.length, 0);

// (2) Press on #modal-backdrop and drag into .dialog then release -> must NOT closeModal
firePointerGesture(modalBackdrop, modalDialog, modalBackdrop);
assert.equal(modalCalls.length, 0);

// (3) Press and release directly on #modal-backdrop -> MUST closeModal with no event arg
firePointerGesture(modalBackdrop, modalBackdrop, modalBackdrop);
assert.equal(modalCalls.length, 1);
assert.equal(modalCalls[0].length, 0);

// (4) Right-click / middle-click / non-primary pointer / pointercancel -> must NOT closeModal
firePointerGesture(modalBackdrop, modalBackdrop, modalBackdrop, { button: 2 });
firePointerGesture(modalBackdrop, modalBackdrop, modalBackdrop, { button: 1 });
firePointerGesture(modalBackdrop, modalBackdrop, modalBackdrop, { isPrimary: false });
firePointerGesture(modalBackdrop, modalBackdrop, modalBackdrop, { cancel: true });
assert.equal(modalCalls.length, 1);

// (5) #drawer-backdrop sibling interaction: press backdrop -> release in drawer, then press in drawer -> release on backdrop -> no stale state
firePointerGesture(drawerBackdrop, drawerPanel, null);
firePointerGesture(drawerPanel, drawerBackdrop, drawerBackdrop);
assert.equal(drawerCalls.length, 0);

// Direct click on #drawer-backdrop -> MUST closeDrawer with no event arg
firePointerGesture(drawerBackdrop, drawerBackdrop, drawerBackdrop);
assert.equal(drawerCalls.length, 1);
assert.equal(drawerCalls[0].length, 0);

// (6) X close buttons and Escape shortcut remain intact
nodes["#modal-close"].onclick();
assert.equal(modalCalls.length, 2);
nodes["#drawer-close"].onclick();
assert.equal(drawerCalls.length, 2);

let escPrevented = false;
window.dispatch("keydown", { key: "Escape", preventDefault() { escPrevented = true; } });
assert.equal(topOverlayClosed, 1);
assert.equal(escPrevented, true);

// Bonus: fallback to mousedown/mouseup when PointerEvent is unavailable
delete window.PointerEvent;
const fallbackRoot = makeNode("fallback-root");
const fallbackBackdrop = makeNode("fallback-backdrop");
const fallbackChild = makeNode("fallback-child");
let fallbackDismissed = 0;
bindBackdropDismiss(fallbackBackdrop, () => { fallbackDismissed += 1; }, fallbackRoot);

fallbackRoot.dispatch("mousedown", { target: fallbackChild, button: 0 }, true);
fallbackRoot.dispatch("mouseup", { target: fallbackBackdrop, button: 0 }, true);
fallbackBackdrop.dispatch("click", { target: fallbackBackdrop }, false);
assert.equal(fallbackDismissed, 0);

fallbackRoot.dispatch("mousedown", { target: fallbackBackdrop, button: 0 }, true);
fallbackRoot.dispatch("mouseup", { target: fallbackBackdrop, button: 0 }, true);
fallbackBackdrop.dispatch("click", { target: fallbackBackdrop }, false);
assert.equal(fallbackDismissed, 1);
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_drawer_actions_layout_contrast_and_interactions_in_node():
    """Verify vertical layered drawer actions, light/dark --ok-fg contrast, input-action-row, and Enter/IME/draft behavior."""
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")

    # 1. Theme foreground contrast for ok buttons (including hover state overriding .btn:hover)
    root_line = [line for line in css.splitlines() if line.startswith(":root{")][0]
    light_line = [line for line in css.splitlines() if line.startswith("html[data-theme=light]{")][0]
    assert "--ok-fg:#07140b" in root_line
    assert "--ok-fg:#ffffff" in light_line
    assert ".btn[data-variant=ok]{border-color:var(--ok);background:var(--ok);color:var(--ok-fg)}" in css
    assert ".btn-ok{border-color:var(--ok);background:var(--ok);color:var(--ok-fg)}" in css
    ok_hover_rule = ".btn.btn-ok:hover,.btn-ok:hover,.btn[data-variant=ok]:hover{border-color:var(--ok);background:color-mix(in srgb,var(--ok) 88%,var(--text));color:var(--ok-fg)}"
    primary_hover_rule = ".btn.btn-primary:hover,.btn-primary:hover,.btn[data-variant=primary]:hover{border-color:var(--signal);background:color-mix(in srgb,var(--signal) 88%,var(--text));color:var(--signal-fg)}"
    danger_hover_rule = ".btn.btn-danger:hover,.btn-danger:hover,.btn[data-variant=danger]:hover{border-color:var(--danger);background:color-mix(in srgb,var(--danger) 88%,#000);color:#ffffff}"
    assert ok_hover_rule in css
    assert primary_hover_rule in css
    assert danger_hover_rule in css
    assert css.index(".btn:hover{") < css.index(ok_hover_rule)

    # 2. Vertical layered .drawer-actions & inline input-action-row rules + preserved flex-shrink contract
    assert ".drawer-header,.drawer-actions,.tabs,.subtabs{flex-shrink:0}" in css
    assert ".drawer-actions{display:flex;flex-direction:column;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line)}" in css
    assert ".drawer-action-row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;width:100%}" in css
    assert ".drawer-action-primary,.drawer-action-secondary{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}" in css
    assert ".drawer-action-note{width:100%;line-height:1.5;overflow-wrap:anywhere}" in css
    assert ".drawer-reply-bar,.input-action-row{display:flex;align-items:center;gap:8px;width:100%}" in css
    assert ".drawer-reply-bar input,.input-action-row input{flex:1 1 200px;width:auto;min-width:0}" in css
    assert ".drawer-reply-bar .btn,.input-action-row .btn{flex-shrink:0}" in css
    assert "@media(max-width:520px)" in css

    # 3. Project modal repository probe row reuses .input-action-row
    proj_modal_slice = js[js.index("function openProjectModal("):]
    assert '<div class="input-action-row">' in proj_modal_slice
    assert 'id="btn-probe"' in proj_modal_slice

    # 4. Node execution tests across all renderDrawerActions states, XSS escaping, Enter/IME, and draft retention
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));

const nodes = new Map();
function makeEl(id) {
  return { id, innerHTML: "", value: "", dataset: {}, onclick: null, onkeydown: null, oninput: null };
}
function resetNodes() {
  nodes.clear();
  nodes.set("#drawer-actions", makeEl("drawer-actions"));
}
function $(sel) {
  const box = nodes.get("#drawer-actions");
  if (sel === "#drawer-actions") return box;
  if (!sel.startsWith("#")) return null;
  const id = sel.slice(1);
  if (!box.innerHTML.includes(`id="${id}"`)) return null;
  if (!nodes.has(sel)) nodes.set(sel, makeEl(id));
  return nodes.get(sel);
}
const $$ = () => [];
const withBusy = (_btn, fn) => fn();
let confirmResult = true;
const confirmDialog = async () => confirmResult;
const sent = [];
const sendTaskAction = (...args) => sent.push(args);
const resynced = [];
const resyncTaskIssue = (...args) => resynced.push(args);

eval(source.slice(source.indexOf("function renderDrawerActions("), source.indexOf("async function resyncTaskIssue(")));

(async () => {
  // AWAITING_GO: layered row + reply bar + Enter submit + IME composition guard
  resetNodes();
  renderDrawerActions({ id: "T-GO", status: "AWAITING_GO" });
  const goHtml = $("#drawer-actions").innerHTML;
  assert.ok(goHtml.includes('class="drawer-action-row"'));
  assert.ok(goHtml.includes('class="drawer-action-primary"'));
  assert.ok(goHtml.includes('class="drawer-action-secondary"'));
  assert.ok(goHtml.includes('class="drawer-reply-bar"'));
  assert.ok(goHtml.includes('id="act-go"') && goHtml.includes('id="act-cancel"'));
  assert.ok(goHtml.includes('id="act-text"') && goHtml.includes('id="act-reply"'));

  $("#act-go").onclick();
  assert.deepEqual(sent.at(-1), ["T-GO", "go", "go"]);

  // Whitespace-only Enter does not submit
  $("#act-text").value = "   ";
  let prevented = false;
  $("#act-text").onkeydown({ key: "Enter", isComposing: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(sent.length, 1);

  // IME composing Enter (isComposing=true or keyCode=229) must NOT submit
  $("#act-text").value = "修订意见";
  prevented = false;
  $("#act-text").onkeydown({ key: "Enter", isComposing: true, preventDefault() { prevented = true; } });
  $("#act-text").onkeydown({ key: "Enter", isComposing: false, keyCode: 229, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(sent.length, 1);

  // Non-composing Enter submits reply
  $("#act-text").onkeydown({ key: "Enter", isComposing: false, keyCode: 13, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.deepEqual(sent.at(-1), ["T-GO", "reply", "修订意见"]);

  // Cancel button
  await $("#act-cancel").onclick();
  assert.deepEqual(sent.at(-1), ["T-GO", "cancel", "cancel"]);

  // NEEDS_USER: note with XSS escaping + action row + reply bar + Enter submit
  resetNodes();
  renderDrawerActions({ id: "T-NU", status: "NEEDS_USER", last_question: "请确认 <script>alert(1)</script>" });
  const nuHtml = $("#drawer-actions").innerHTML;
  assert.ok(nuHtml.includes('class="drawer-action-note small"'));
  assert.ok(!nuHtml.includes("<script>alert(1)</script>"));
  assert.ok(nuHtml.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(nuHtml.includes('class="drawer-action-row"'));
  assert.ok(nuHtml.includes('class="drawer-reply-bar"'));
  assert.ok(nuHtml.includes('id="act-retry"') && nuHtml.includes('id="act-cancel"'));
  $("#act-retry").onclick();
  assert.deepEqual(sent.at(-1), ["T-NU", "retry", "retry"]);
  $("#act-text").value = "继续执行";
  $("#act-text").onkeydown({ key: "Enter", isComposing: false, preventDefault() {} });
  assert.deepEqual(sent.at(-1), ["T-NU", "reply", "继续执行"]);

  // AWAITING_RELEASE: note + action row
  resetNodes();
  renderDrawerActions({
    id: "T-AR",
    status: "AWAITING_RELEASE",
    merged_sha: "abcdef1234567890",
    release_plan: { recipe: "prod<tag>", irreversible: true },
  });
  const arHtml = $("#drawer-actions").innerHTML;
  assert.ok(arHtml.includes('class="drawer-action-note small"'));
  assert.ok(arHtml.includes("abcdef12"));
  assert.ok(arHtml.includes("prod&lt;tag&gt;"));
  assert.ok(!arHtml.includes("prod<tag>"));
  assert.ok(arHtml.includes('class="drawer-action-row"'));
  assert.ok(arHtml.includes('id="act-release"') && arHtml.includes('id="act-skip-release"'));
  await $("#act-release").onclick();
  assert.deepEqual(sent.at(-1), ["T-AR", "release", "release"]);
  await $("#act-skip-release").onclick();
  assert.deepEqual(sent.at(-1), ["T-AR", "skip_release", "跳过发布"]);

  // RELEASE_FAILED: note with XSS escaping + action row
  resetNodes();
  renderDrawerActions({
    id: "T-RF",
    status: "RELEASE_FAILED",
    merged_sha: "1234567890abcdef",
    error_message: "boom <img src=x onerror=1>",
  });
  const rfHtml = $("#drawer-actions").innerHTML;
  assert.ok(rfHtml.includes('class="drawer-action-note small"'));
  assert.ok(rfHtml.includes("&lt;img src=x onerror=1&gt;"));
  assert.ok(!rfHtml.includes("<img src=x"));
  assert.ok(rfHtml.includes('class="drawer-action-row"'));
  assert.ok(rfHtml.includes('id="act-release"') && rfHtml.includes('id="act-skip-release"'));

  // QUEUED: action row preserving 取消排队 and #act-cancel
  resetNodes();
  renderDrawerActions({ id: "T-Q", status: "QUEUED" });
  const qHtml = $("#drawer-actions").innerHTML;
  assert.ok(qHtml.includes('class="drawer-action-row"'));
  assert.ok(qHtml.includes("取消排队"));
  assert.ok(qHtml.includes('id="act-cancel"'));

  // DEVELOPING: action row with badge + #act-cancel
  resetNodes();
  renderDrawerActions({ id: "T-DEV", status: "DEVELOPING" });
  const devHtml = $("#drawer-actions").innerHTML;
  assert.ok(devHtml.includes('class="drawer-action-row"'));
  assert.ok(devHtml.includes("运行中：DEVELOPING"));
  assert.ok(devHtml.includes('id="act-cancel"'));

  // Terminal state: drawer-terminal-bar + resync button + reopen bar (DONE/FAILED/CANCELLED)
  resetNodes();
  renderDrawerActions({ id: "T-END", status: "FAILED", issue_number: 7, can_resync_issue: true, error_message: "<b>err</b>" });
  const endHtml = $("#drawer-actions").innerHTML;
  assert.ok(endHtml.includes('class="drawer-terminal-bar"'));
  assert.ok(endHtml.includes("&lt;b&gt;err&lt;/b&gt;"));
  assert.ok(endHtml.includes('id="act-resync-issue"'));
  assert.ok(endHtml.includes('id="act-reopen"'));
  $("#act-resync-issue").onclick();
  assert.deepEqual(resynced.at(-1), ["T-END", 7]);
  $("#act-text").value = "补充反馈重开";
  $("#act-reopen").onclick();
  assert.deepEqual(sent.at(-1), ["T-END", "reopen", "补充反馈重开"]);

  // RELEASE_FAILED must NOT show reopen bar
  assert.ok(!rfHtml.includes('id="act-reopen"'));

  // AWAITING_GO S/M/L quick tier switcher (downgrade allowed)
  resetNodes();
  renderDrawerActions({ id: "T-TIER", status: "AWAITING_GO", tier: "L" });
  assert.ok($("#drawer-actions").innerHTML.includes('id="act-tier-S"'));
  $("#act-tier-S").onclick();
  assert.deepEqual(sent.at(-1), ["T-TIER", "set_tier", "S", { tier: "S" }]);

  // NEEDS_USER in DEVELOPING: allowed_resume_stages selector & downgrade disabled
  resetNodes();
  renderDrawerActions({
    id: "T-NU2",
    status: "NEEDS_USER",
    paused_stage: "DEVELOPING",
    tier: "M",
    allowed_resume_stages: ["PLANNING", "DEVELOPING"],
  });
  const nu2Html = $("#drawer-actions").innerHTML;
  assert.ok(nu2Html.includes('id="act-resume-stage"'));
  assert.ok(nu2Html.includes('value="PLANNING"') && nu2Html.includes('value="DEVELOPING"'));
  assert.ok(!nu2Html.includes('value="AUDITING"') && !nu2Html.includes('value="RELEASING"'));
  assert.ok(nu2Html.includes('id="act-tier-S"') && nu2Html.includes("disabled"));
  $("#act-resume-stage").value = "PLANNING";
  $("#act-retry").onclick();
  assert.deepEqual(sent.at(-1), ["T-NU2", "retry", "retry", { resume_stage: "PLANNING" }]);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_web_ui_409_handling_workflow_labels_bot_access_and_project_lock():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")

    # 1. Static presence checks for new badges, select, warning banner, and CSS rules
    assert "当前执行链路" in js
    assert "规划/受限（未接入自动交付）" in js
    assert '<select name="default_workflow">' in js
    assert 'id="proj-wf-warning"' in js
    assert "已锁定项目" in js
    assert "操作被拒绝：" in js
    assert ".bot-access-conflict" in css
    assert ".wf-warn-banner" in css
    assert ".project-lock-badge" in css

    # 2. Node execution test for sendTaskAction 409 refresh, renderWorkflows, and renderBots
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("function formatAccessLabel("), source.indexOf("function openBotModal(")));
eval(source.slice(source.indexOf("async function renderWorkflows("), source.indexOf("function openWorkflowModal(")));

const state = { tab: "tasks", bots: [], workflows: [] };
const toasts = [];
const toast = (msg, tone) => toasts.push([msg, tone]);
let refreshedDrawer = 0;
let refreshedBoard = 0;
const refreshDrawer = () => { refreshedDrawer += 1; };
const refreshTasksBoard = () => { refreshedBoard += 1; };
const render = () => {};
const confirmDialog = async () => true;
const withBusy = (_el, fn) => fn();
const $ = () => ({ onclick: null });
const $$ = () => [];

let apiImpl = async () => ({});
const api = (...args) => apiImpl(...args);

eval(source.slice(source.indexOf("async function sendTaskAction("), source.indexOf("async function renderDrawerBody(")));

(async () => {
  // 409 error shows "操作被拒绝：" error toast and triggers drawer + board refresh
  apiImpl = async () => {
    const e = new Error("任务已处于终态（DONE），无法取消。");
    e.status = 409;
    throw e;
  };
  await sendTaskAction("DF-1", "cancel", "cancel");
  assert.deepEqual(toasts.at(-1), ["操作被拒绝：任务已处于终态（DONE），无法取消。", "error"]);
  assert.equal(refreshedDrawer, 1);
  assert.equal(refreshedBoard, 1);

  // Workflows rendering shows execution labels and escapes HTML
  apiImpl = async () => [
    { id: "standard_delivery", name: "Standard", description: "desc", builtin: true, executable: true, execution_status: "executable", execution_label: "当前执行链路", steps: [] },
    { id: "quick_fix", name: "Quick<Fix>", description: "desc2", builtin: true, executable: false, execution_status: "restricted", execution_label: "规划/受限（未接入自动交付）", steps: [] },
  ];
  const wfBox = { innerHTML: "" };
  await renderWorkflows(wfBox);
  assert.ok(wfBox.innerHTML.includes("当前执行链路"));
  assert.ok(wfBox.innerHTML.includes("规划/受限（未接入自动交付）"));
  assert.ok(wfBox.innerHTML.includes("Quick&lt;Fix&gt;"));
  assert.ok(!wfBox.innerHTML.includes("Quick<Fix>"));

  // Bots rendering shows required/effective access and conflict banner
  apiImpl = async () => [
    { id: "dev", name: "DevBot", cli: "codex", model: "m", effort: "high", mode: "read_only", required_access: "workspace_write", effective_access: "blocked", access_conflict: true, has_feishu_binding: false, description: "" },
    { id: "supervisor", name: "SupBot", cli: "agy", model: "m", effort: "high", mode: "workspace_write", required_access: "read_only", effective_access: "read_only", access_conflict: false, has_feishu_binding: true, description: "" },
  ];
  const botBox = { innerHTML: "" };
  await renderBots(botBox);
  assert.ok(botBox.innerHTML.includes("阶段要求：可写 · 实际执行：已阻断（配置冲突）"));
  assert.ok(botBox.innerHTML.includes("bot-access-conflict"));
  assert.ok(botBox.innerHTML.includes("阶段要求：只读 · 实际执行：只读"));
  assert.ok(botBox.innerHTML.includes("实际只读执行"));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)


def test_css_variables_all_defined_in_dark_and_light_themes():
    """Every var(--*) referenced across styles.css, index.html, and app.js must be defined in :root."""
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")

    root_match = re.search(r":root\{([^}]+)\}", css)
    light_match = re.search(r"html\[data-theme=light\]\{([^}]+)\}", css)
    assert root_match and light_match
    root_vars = set(re.findall(r"(--[a-zA-Z0-9-]+)\s*:", root_match.group(1)))
    light_vars = set(re.findall(r"(--[a-zA-Z0-9-]+)\s*:", light_match.group(1)))

    referenced = set(re.findall(r"var\(\s*(--[a-zA-Z0-9-]+)", css + "\n" + html + "\n" + js))
    assert referenced
    missing = referenced - root_vars
    assert not missing, f"Undefined CSS variables referenced: {sorted(missing)}"
    # Ensure legacy undefined tokens are completely removed
    for legacy_var in ("--accent", "--panel", "--panel-2"):
        assert legacy_var not in referenced
    # Every theme color token defined in light theme must exist in root, and key palette tokens must exist in light theme
    assert light_vars.issubset(root_vars)
    for color_tok in ("--bg", "--surface-1", "--surface-2", "--line", "--line-strong", "--text", "--text-2", "--signal", "--run", "--ok", "--danger"):
        assert color_tok in root_vars and color_tok in light_vars


def test_routing_deeplink_login_recovery_single_render_and_logout_cleanup_in_node():
    """Verify unauthenticated query/hash deep-link recovery after login, localStorage restore, #/invalid fallback, single render, and logout/401 SSE cleanup."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

let currentUrl = new URL("http://127.0.0.1:8787/?task=DF-1225-001&sub=logs");
const hashListeners = [];
const window = {
  location: {
    get href() { return currentUrl.href; },
    get search() { return currentUrl.search; },
    get hash() { return currentUrl.hash; },
    set hash(v) {
      const next = v ? (v.startsWith("#") ? v : "#" + v) : "";
      if (currentUrl.hash === next) return;
      currentUrl.hash = next;
      for (const fn of hashListeners) fn();
    },
  },
  history: {
    replaceState(_s, _t, url) {
      currentUrl = new URL(url.href || String(url), currentUrl.href);
    },
  },
  addEventListener(name, fn) {
    if (name === "hashchange") hashListeners.push(fn);
  },
};
const document = { visibilityState: "visible" };
const storage = new Map([["devflow-tab", "projects"]]);
const localStorage = {
  getItem(k) { return storage.has(k) ? storage.get(k) : null; },
  setItem(k, v) { storage.set(k, String(v)); },
};

const state = {
  tab: "tasks",
  theme: "dark",
  auth: { authenticated: false, auth_required: true, is_local: false, lan_urls: [] },
  projects: [{ id: "rayctl", label: "rayctl" }],
  bots: [{ id: "dev" }],
  workflows: [{ id: "standard_delivery" }],
  scheduleMeta: { timezone: "Asia/Shanghai" },
  drawerTaskId: null,
  drawerSub: "plan",
  selectedLogFile: "a.log",
  logCursor: { file: "a.log", nextBefore: 100, hasMore: true },
  sse: null,
  boardVersion: "v1",
  boardScopeKey: "*",
  activeTaskCount: 1,
  queuedTaskCount: 0,
  lastBoard: { tasks: [{ id: "DF-1" }] },
  drawerDrafts: new Map([["DF-1", "secret draft"]]),
  drawerSignature: "sig",
  drawerEventId: 10,
};

function makeEl(id, hidden = true) {
  const cls = new Set(hidden ? ["hidden"] : []);
  return {
    id,
    innerHTML: "",
    textContent: "",
    value: "",
    dataset: {},
    classList: {
      add(c) { cls.add(c); },
      remove(c) { cls.delete(c); },
      toggle(c, force) { if (force) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
}
const nodes = {
  "#content": makeEl("content", false),
  "#drawer": makeEl("drawer", false),
  "#drawer-backdrop": makeEl("drawer-backdrop", false),
  "#drawer-title": makeEl("drawer-title", false),
  "#drawer-meta": makeEl("drawer-meta", false),
  "#drawer-actions": makeEl("drawer-actions", false),
  "#drawer-body": makeEl("drawer-body", false),
  "#modal-backdrop": makeEl("modal-backdrop", true),
  "#modal-body": makeEl("modal-body", false),
  "#confirm-backdrop": makeEl("confirm-backdrop", true),
  "#login-overlay": makeEl("login-overlay", true),
  "#login-token": makeEl("login-token", false),
  "#login-error": makeEl("login-error", true),
  "#login-form": makeEl("login-form", false),
  "#btn-refresh": makeEl("btn-refresh", false),
  "#btn-theme": makeEl("btn-theme", false),
  "#btn-logout": makeEl("btn-logout", false),
  "#drawer-close": makeEl("drawer-close", false),
  "#modal-close": makeEl("modal-close", false),
  "#page-title": makeEl("page-title", false),
  "#lan-box": makeEl("lan-box", false),
  "#health-badge": makeEl("health-badge", false),
};
const navButtons = ["tasks", "history", "projects", "bots", "workflows", "memory", "schedules", "models"].map((tab) => {
  const btn = makeEl(`nav-${tab}`, false);
  btn.dataset.tab = tab;
  btn.setAttribute = () => {};
  return btn;
});
const $ = (sel) => nodes[sel] || null;
const $$ = (sel) => (sel === "#nav button" ? navButtons : []);
const esc = String;
const TAB_TITLES = { tasks: "工作台", history: "任务历史", projects: "项目中心", bots: "Bot 中心", workflows: "工作流编排", memory: "记忆与规范", schedules: "定时任务", models: "模型与系统" };
const overlayStack = [{ el: nodes["#drawer"] }];
const closeOverlay = (el) => {
  const idx = overlayStack.findIndex((e) => e.el === el);
  if (idx >= 0) overlayStack.splice(idx, 1);
  el.classList.add("hidden");
};
const closeModal = () => closeOverlay(nodes["#modal-backdrop"]);
const bindBackdropDismiss = () => {};
const withBusy = (_b, fn) => fn();
const toast = () => {};
const applyTheme = () => {};
let boardPollStopped = 0;
let liveTickStopped = 0;
const stopBoardPoll = () => { boardPollStopped += 1; };
const stopLiveTicker = () => { liveTickStopped += 1; };
const scheduleBoardPoll = () => {};
let loginShown = 0;
const showLogin = () => { loginShown += 1; nodes["#login-overlay"].classList.remove("hidden"); };
const hideLogin = () => { nodes["#login-overlay"].classList.add("hidden"); };

const opened = [];
const openTaskDrawer = async (id, sub) => {
  opened.push({ id, sub, tab: state.tab });
  state.drawerTaskId = id;
  state.drawerSub = sub;
  nodes["#drawer"].classList.remove("hidden");
};
const renderedTabs = [];
const renderTasks = async () => { renderedTabs.push("tasks"); };
const renderHistory = async () => { renderedTabs.push("history"); };
const renderProjects = async () => { renderedTabs.push("projects"); };
const renderBots = async () => { renderedTabs.push("bots"); };
const renderWorkflows = async () => { renderedTabs.push("workflows"); };
const renderMemory = async () => { renderedTabs.push("memory"); };
const renderSchedules = async () => { renderedTabs.push("schedules"); };
const renderModels = async () => { renderedTabs.push("models"); };

let authOk = false;
let fetchImpl = async (path) => {
  if (path === "/api/auth/status") return { status: 200, ok: true, text: async () => JSON.stringify({ authenticated: authOk, auth_required: true, is_local: false, lan_urls: [] }) };
  if (path === "/api/auth/login") { authOk = true; return { status: 200, ok: true, text: async () => '{"authenticated":true}' }; }
  if (path === "/api/auth/logout") { authOk = false; return { status: 200, ok: true, text: async () => '{"authenticated":false}' }; }
  return { status: 401, ok: false, text: async () => '{"error":"auth"}' };
};
const fetch = (...args) => fetchImpl(...args);

eval([
  source.slice(source.indexOf("function parseHash"), source.indexOf("\nconst initialHash")),
  source.slice(source.indexOf("async function api("), source.indexOf("function applyTheme")),
  source.slice(source.indexOf("function stopSSE("), source.indexOf("function stopLiveTicker")),
  source.slice(source.indexOf("function navigateToTab("), source.indexOf("async function renderTasks")),
  source.slice(source.indexOf("async function applyRouteAndRender"), source.lastIndexOf("applyTheme();")),
].join("\n"));

bindGlobalEvents();

(async () => {
  // 1. Unauthenticated visit to /?task=DF-1225-001&sub=logs -> shows login, after login opens target drawer ONCE
  assert.equal(await loadAuthAndChrome(), false);
  assert.equal(opened.length, 0);
  nodes["#login-token"].value = "tok";
  await nodes["#login-form"].onsubmit({ preventDefault() {}, target: { querySelector: () => ({}) } });
  assert.deepEqual(renderedTabs, ["tasks"]);
  assert.deepEqual(opened, [{ id: "DF-1225-001", sub: "logs", tab: "tasks" }]);

  // 2. Unauthenticated visit to #/tasks/DF-1225-002/plan -> after login opens DF-1225-002 on plan ONCE
  opened.length = 0;
  renderedTabs.length = 0;
  authOk = false;
  currentUrl = new URL("http://127.0.0.1:8787/#/tasks/DF-1225-002/plan");
  assert.equal(await loadAuthAndChrome(), false);
  nodes["#login-token"].value = "tok";
  await nodes["#login-form"].onsubmit({ preventDefault() {}, target: { querySelector: () => ({}) } });
  assert.deepEqual(renderedTabs, ["tasks"]);
  assert.deepEqual(opened, [{ id: "DF-1225-002", sub: "plan", tab: "tasks" }]);

  // 3. No hash visit to / restores localStorage valid tab ("projects")
  renderedTabs.length = 0;
  opened.length = 0;
  currentUrl = new URL("http://127.0.0.1:8787/");
  storage.set("devflow-tab", "projects");
  await applyRouteAndRender();
  assert.equal(state.tab, "projects");
  assert.deepEqual(renderedTabs, ["projects"]);
  assert.equal(opened.length, 0);

  // 4. Invalid hash #/invalid falls back to tasks (NOT models) and normalizes URL
  renderedTabs.length = 0;
  currentUrl = new URL("http://127.0.0.1:8787/#/invalid");
  await applyRouteAndRender();
  assert.equal(state.tab, "tasks");
  assert.deepEqual(renderedTabs, ["tasks"]);
  assert.equal(currentUrl.hash, "#/tasks");
  // render() itself also guards unknown state.tab
  renderedTabs.length = 0;
  state.tab = "totally_unknown";
  await render();
  assert.equal(state.tab, "tasks");
  assert.deepEqual(renderedTabs, ["tasks"]);

  // 5. Sidebar click switches tab via single path -> strictly 1 render() call
  renderedTabs.length = 0;
  const histBtn = navButtons.find((b) => b.dataset.tab === "history");
  histBtn.onclick();
  assert.equal(state.tab, "history");
  assert.equal(currentUrl.hash, "#/history");
  assert.deepEqual(renderedTabs, ["history"]);

  // 6. Logout closes EventSource and clears in-memory state
  let sseClosed = 0;
  state.sse = { close() { sseClosed += 1; } };
  state.lastBoard = { tasks: [{ id: "secret" }] };
  state.projects = [{ id: "p1" }];
  state.drawerDrafts.set("DF-1", "draft");
  nodes["#content"].innerHTML = "sensitive dom";
  await nodes["#btn-logout"].onclick();
  assert.equal(sseClosed, 1);
  assert.equal(state.sse, null);
  assert.equal(state.lastBoard, null);
  assert.deepEqual(state.projects, []);
  assert.equal(state.drawerDrafts.size, 0);
  assert.equal(nodes["#content"].innerHTML, "");

  // 7. 401 response also closes EventSource, clears state, and preserves deep-link URL
  let sseClosed401 = 0;
  state.sse = { close() { sseClosed401 += 1; } };
  state.lastBoard = { tasks: [{ id: "secret2" }] };
  currentUrl = new URL("http://127.0.0.1:8787/?task=DF-999&sub=diff");
  await assert.rejects(api("/api/board"), /登录/);
  assert.equal(sseClosed401, 1);
  assert.equal(state.sse, null);
  assert.equal(state.lastBoard, null);
  assert.equal(currentUrl.search, "?task=DF-999&sub=diff");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_workbench_stats_history_tz_logs_pagination_and_schedules_ui_in_node():
    """Verify workbench stat card totals, navigateToHistory reset, UTC+8 localDateBoundsToUtc, static/SSE logs pagination, and schedules meta UI."""
    import os

    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("const STATUS_META"), source.indexOf("function parseHash")));
eval(source.slice(source.indexOf("function parseHash"), source.indexOf("\nconst initialHash")));
eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("function fmtTime("), source.indexOf("let toastTimer")));

// 1. localDateBoundsToUtc in Asia/Shanghai (UTC+8)
const bounds = localDateBoundsToUtc("2026-12-25", "2026-12-25");
assert.equal(bounds.tsFrom, "2026-12-24T16:00:00Z");
assert.equal(bounds.tsTo, "2026-12-25T16:00:00Z");
const taskUrl = buildTaskListUrl({ scope: "terminal", tsFrom: bounds.tsFrom, tsTo: bounds.tsTo });
assert.ok(taskUrl.includes("ts_from=2026-12-24T16%3A00%3A00Z"));
assert.ok(taskUrl.includes("ts_to=2026-12-25T16%3A00%3A00Z"));

// 2. Workbench stat cards: attention = AWAITING_GO + AWAITING_RELEASE + NEEDS_USER; terminal card = 累计结束 across 4 terminal statuses
eval(source.slice(source.indexOf("function boardStatsHtml("), source.indexOf("function bindTaskCards")));
const statsHtml = boardStatsHtml({
  counts: { PLANNING: 1, AWAITING_GO: 2, AWAITING_RELEASE: 1, NEEDS_USER: 3, DONE: 5, RELEASE_FAILED: 2, FAILED: 1, CANCELLED: 4 },
  active_tasks: 1,
  queued_tasks: 0,
  attention_tasks: 6,
  terminal_total: 12,
  project_count: 2,
  schedule_count: 1,
});
assert.ok(statsHtml.includes("待确认方案 2 · 待发布 1 · 阻塞待介入 3"));
assert.ok(statsHtml.includes("累计结束"));
assert.ok(statsHtml.includes(">12<"));
assert.ok(statsHtml.includes("已完成 5 · 发布失败 2 · 失败 1 · 已取消 4"));
assert.ok(!statsHtml.includes("累计完成"));

// 3. navigateToHistory clears residual search/date filters and navigates to terminal status
let hashVal = "#/tasks";
const window = {
  location: {
    get hash() { return hashVal; },
    set hash(v) { hashVal = v.startsWith("#") ? v : "#" + v; },
  },
};
const localStorage = { setItem() {} };
const state = {
  tab: "tasks",
  projectFilter: "rayctl",
  historyStatus: "DONE",
  historyProject: "old",
  historyQuery: "stale keyword",
  historyDays: "7",
  historyDateFrom: "2026-01-01",
  historyDateTo: "2026-01-02",
  historyPage: 4,
  drawerTaskId: "T-TERM",
  drawerSub: "logs",
  drawerBodyRequest: 0,
  selectedLogFile: "",
  rawLogs: false,
  autoScroll: true,
  sse: null,
  logCursor: null,
  scheduleMeta: null,
  projects: [],
};
const render = () => {};
const closeDrawer = () => {};
eval([
  source.slice(source.indexOf("function parseHash"), source.indexOf("\nconst initialHash")),
  source.slice(source.indexOf("function navigateToTab("), source.indexOf("async function renderTasks")),
].join("\n"));
navigateToHistory({ status: "terminal", projectId: "rayctl" });
assert.equal(hashVal, "#/history");
assert.equal(state.historyStatus, "terminal");
assert.equal(state.historyProject, "rayctl");
assert.equal(state.historyQuery, "");
assert.equal(state.historyDays, "");
assert.equal(state.historyDateFrom, "");
assert.equal(state.historyDateTo, "");
assert.equal(state.historyPage, 1);

// 4. Terminal task logs use GET /api/tasks/<id>/logs (NO EventSource) + "加载更早日志" prepends and preserves scroll position
function makeDomNode(tag = "div") {
  const cls = new Set();
  const children = [];
  let textVal = "";
  return {
    tag,
    children,
    childNodes: children,
    get textContent() { return textVal; },
    set textContent(v) { textVal = String(v ?? ""); children.length = 0; },
    innerHTML: "",
    scrollTop: 0,
    get scrollHeight() { return children.length * 20; },
    get firstChild() { return children[0] || null; },
    appendChild(n) { children.push(n); return n; },
    insertBefore(n, ref) {
      const idx = ref ? children.indexOf(ref) : -1;
      if (idx >= 0) children.splice(idx, 0, n);
      else children.unshift(n);
      return n;
    },
    removeChild(n) {
      const idx = children.indexOf(n);
      if (idx >= 0) children.splice(idx, 1);
    },
    classList: {
      toggle(c, force) { if (force) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
    disabled: false,
  };
}
const document = { createElement: (t) => makeDomNode(t) };
const termEl = makeDomNode("div");
const olderBtn = makeDomNode("button");
olderBtn.classList.toggle("hidden", true);
const fileSel = makeDomNode("select");
const chkRaw = makeDomNode("input");
const chkScroll = makeDomNode("input");
const drawerBody = makeDomNode("div");
const schedAddBtn = makeDomNode("button");
const $ = (sel) => ({
  "#drawer-body": drawerBody,
  "#log-terminal": termEl,
  "#btn-load-older-logs": olderBtn,
  "#log-file-sel": fileSel,
  "#chk-raw": chkRaw,
  "#chk-scroll": chkScroll,
  "#btn-add-sched": schedAddBtn,
}[sel] || null);
const $$ = () => [];
const stopSSE = () => { if (state.sse) { state.sse.close(); state.sse = null; } };
const renderMarkdown = (s) => s;

const esInstances = [];
class EventSource {
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.closed = false;
    esInstances.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  emit(type, data) {
    for (const fn of this.listeners.get(type) || []) fn({ data });
  }
  close() { this.closed = true; }
}

const apiCalls = [];
const api = async (url) => {
  apiCalls.push(url);
  if (url === "/api/tasks/T-TERM/logs?limit=200") {
    return { file: "20261226-000100-dev-codex.live.log", lines: ["L3", "L4"], next_before: 100, has_more: true, eof_offset: 200, is_terminal: true };
  }
  if (url.startsWith("/api/tasks/T-TERM/logs?limit=200&before=100")) {
    return { file: "20261226-000100-dev-codex.live.log", lines: ["L1", "L2"], next_before: 0, has_more: false, eof_offset: 200, is_terminal: true };
  }
  if (url.startsWith("/api/tasks/T-RUN/logs?limit=200&file=old.live.log")) {
    return { file: "old.live.log", lines: ["OLD1"], next_before: 0, has_more: false, eof_offset: 10, is_terminal: false };
  }
  if (url === "/api/schedules") return [{ id: "s1", name: "巡检", cron_expr: "0 9 * * *", mode: "task", project_id: "rayctl", prompt: "hi", enabled: 1 }];
  if (url === "/api/schedules/runs") return [{ schedule_id: "s1", status: "ok", summary: "done", started_at: "2026-12-25T08:00:00Z", finished_at: "2026-12-25T08:00:15Z" }];
  if (url === "/api/projects") return [{ id: "rayctl", label: "rayctl" }];
  if (url === "/api/schedules/meta") return { timezone: "Asia/Shanghai", utc_offset: "UTC+08:00", timezone_label: "Asia/Shanghai (UTC+08:00)", require_plan_approval: false };
  throw new Error("unexpected url: " + url);
};

eval(source.slice(source.indexOf("async function renderDrawerBody"), source.indexOf("\n}", source.indexOf("function connectLogSSE")) + 2));

(async () => {
  await renderDrawerBody({ id: "T-TERM", status: "DONE", log_files: ["20261226-000100-dev-codex.live.log"] });
  await new Promise((r) => setImmediate(r));
  assert.equal(esInstances.length, 0);
  assert.deepEqual(termEl.children.map((n) => n.textContent), ["L3", "L4"]);
  assert.equal(olderBtn.classList.contains("hidden"), false);

  // Scroll to top=10, click "加载更早日志" -> prepends L1, L2 and preserves scrollTop
  termEl.scrollTop = 10;
  await olderBtn.onclick();
  assert.deepEqual(termEl.children.map((n) => n.textContent), ["L1", "L2", "L3", "L4"]);
  assert.equal(termEl.scrollTop, 50); // 10 + (80 - 40)
  assert.equal(olderBtn.classList.contains("hidden"), true);

  // Selecting an older historical log file on a RUNNING task also uses static JSON (no EventSource)
  state.drawerTaskId = "T-RUN";
  state.selectedLogFile = "old.live.log";
  await renderDrawerBody({ id: "T-RUN", status: "DEVELOPING", log_files: ["old.live.log", "new.live.log"], latest_log_file: "new.live.log" });
  await new Promise((r) => setImmediate(r));
  assert.equal(esInstances.length, 0);

  // Following latest log on a RUNNING task opens SSE, handles meta.reset without duplication, and closes on eof
  state.selectedLogFile = "";
  await renderDrawerBody({ id: "T-RUN", status: "DEVELOPING", log_files: ["old.live.log", "new.live.log"], latest_log_file: "new.live.log" });
  assert.equal(esInstances.length, 1);
  const es = esInstances[0];
  es.emit("meta", JSON.stringify({ file: "new.live.log", next_before: 0, has_more: false, reset: true }));
  es.onmessage({ data: "line-A" });
  es.onmessage({ data: "line-B" });
  assert.deepEqual(termEl.children.map((n) => n.textContent), ["line-A", "line-B"]);
  // Simulate reconnect with reset:true -> clears before replaying so no duplicate lines!
  es.emit("meta", JSON.stringify({ file: "new.live.log", next_before: 0, has_more: false, reset: true }));
  assert.deepEqual(termEl.children, []);
  es.onmessage({ data: "line-A" });
  es.onmessage({ data: "line-B" });
  assert.deepEqual(termEl.children.map((n) => n.textContent), ["line-A", "line-B"]);
  es.emit("eof", JSON.stringify({ reason: "terminal" }));
  assert.equal(es.closed, true);
  assert.equal(state.sse, null);

  // 5. Schedules page renders dynamic timezone, require_plan_approval=false copy, and real 15s duration
  let modalHtml = "";
  const openModal = (_t, html) => { modalHtml = html; };
  const schedContainer = makeDomNode("div");
  eval(source.slice(source.indexOf("async function renderSchedules"), source.indexOf("async function renderModels")));
  await renderSchedules(schedContainer);
  assert.ok(schedContainer.innerHTML.includes("Asia/Shanghai (UTC+08:00)"));
  assert.ok(schedContainer.innerHTML.includes("未开启审批闸门"));
  assert.ok(schedContainer.innerHTML.includes("15s"));
  openScheduleModal(null);
  assert.ok(modalHtml.includes("Asia/Shanghai (UTC+08:00)"));
  assert.ok(modalHtml.includes("规划后自动开发"));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    env = dict(os.environ)
    env["TZ"] = "Asia/Shanghai"
    subprocess.run(["node", "-e", script, str(js_path)], check=True, env=env)


def test_argv_lines_round_trip_and_validation_in_node():
    """Verify formatArgvLines/parseArgvLines lossless round-trip and strict rejection of shell-quoted lines."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
eval(source.slice(source.indexOf("function formatArgvLines("), source.indexOf("function hasReleaseDesignBlockers(")));

const cmds = [
  ["pytest", "-v"],
  ["pytest", "-k", "not slow"],
  ["echo", 'say "hello"', "it's", "back\\slash"],
  ["cmd", "--empty", ""],
  ["[bracket]", "arg"],
];
const formatted = formatArgvLines(cmds);
const lines = formatted.split("\n");
assert.equal(lines[0], "pytest -v");
assert.equal(lines[1], '["pytest","-k","not slow"]');
assert.deepEqual(parseArgvLines(formatted, "测试命令"), cmds);

// Non-JSON line with quotes or backslash throws with line number
assert.throws(
  () => parseArgvLines('pytest -v\npytest -k "not slow"', "测试命令"),
  /第 2 行/
);
assert.throws(
  () => parseArgvLines("echo foo\\bar", "测试命令"),
  /第 1 行/
);
// Invalid JSON array or empty array throws with line number
assert.throws(() => parseArgvLines("[]", "测试命令"), /第 1 行/);
assert.throws(() => parseArgvLines("[1, 2]", "测试命令"), /第 1 行/);
assert.throws(() => parseArgvLines("[broken", "测试命令"), /第 1 行/);
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_bot_modal_structured_fallback_effort_max_and_xss_in_node():
    """Verify openBotModal exposes effort=max, preserves hidden fallback keys, escapes XSS, and emits typed JSON."""
    js_path = STATIC / "app.js"
    js_src = js_path.read_text(encoding="utf-8")
    assert "4 角色模型链热配置" not in js_src
    assert 'BOT_EFFORT_OPTIONS = ["low", "medium", "high", "xhigh", "max"]' in js_src

    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));

const apiCalls = [];
const toasts = [];
let modalHtml = "";
let modalMount = null;
let modalClosed = false;
let rendered = 0;

const state = { bots: [] };
const toast = (msg, tone) => toasts.push({ msg, tone });
const closeModal = () => { modalClosed = true; };
const render = () => { rendered += 1; };
const withBusy = (_btn, fn) => fn();
const confirmDialog = async () => true;
const $ = () => null;
const $$ = () => [];
function openModal(_title, html, onMount) {
  modalHtml = html;
  modalMount = onMount;
}
async function api(url, opts = {}) {
  apiCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
  return { ok: true };
}

eval(source.slice(source.indexOf("const BOT_CLI_OPTIONS"), source.indexOf("async function renderWorkflows(")));

(async () => {
  const existingBot = {
    id: "dev",
    name: "Dev <script>alert(1)</script>",
    description: "Desc <b>x</b>",
    cli: "codex",
    model: "gpt-6.2-astra",
    effort: "max",
    mode: "workspace_write",
    service_tier: "priority",
    timeout_sec: 2400,
    idle_timeout_sec: 240,
    heartbeat_sec: 180,
    system_prompt: "prompt <img src=x>",
    fallback: [
      {
        cli: "codex",
        model: "gpt-6.2-sol",
        effort: "max",
        timeout_sec: 1800,
        idle_timeout_sec: 200,
        heartbeat_sec: 180,
        service_tier: "flex",
        system_prompt: "hidden fallback prompt",
        mode: "workspace_write",
        custom_hidden: "keep-value",
      },
    ],
  };

  openBotModal(existingBot);
  assert.ok(modalHtml.includes('value="max" selected'));
  assert.ok(!modalHtml.includes("<script>alert(1)</script>"));
  assert.ok(modalHtml.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(!modalHtml.includes("<img src=x>"));
  assert.ok(modalHtml.includes('data-fb-field="cli"'));
  assert.ok(modalHtml.includes('data-fb-field="service_tier"'));

  const fbListEl = {
    innerHTML: "",
    querySelectorAll: () => [],
  };
  const form = {
    id: { value: "dev" },
    name: { value: "Dev Bot" },
    description: { value: "Updated desc" },
    cli: { value: "codex" },
    model: { value: "gpt-6.2-astra" },
    effort: { value: "max" },
    mode: { value: "workspace_write" },
    service_tier: { value: "priority" },
    timeout_sec: { value: "2400" },
    idle_timeout_sec: { value: "240" },
    heartbeat_sec: { value: "180" },
    system_prompt: { value: "keep clean" },
    querySelector: () => ({}),
  };
  modalMount({
    querySelector: (sel) => {
      if (sel === "#bot-form") return form;
      if (sel === "#bot-fallback-list") return fbListEl;
      if (sel === "#btn-add-fallback") return { onclick: null };
      if (sel === "#bot-cancel") return { onclick: null };
      return null;
    },
  });

  await form.onsubmit({ preventDefault() {} });
  assert.equal(modalClosed, true);
  assert.equal(rendered, 1);
  const putCall = apiCalls.find((c) => c.url === "/api/bots/dev" && c.method === "PUT");
  assert.ok(putCall, "Expected PUT /api/bots/dev");
  assert.equal(putCall.body.effort, "max");
  assert.strictEqual(putCall.body.timeout_sec, 2400);
  assert.strictEqual(putCall.body.idle_timeout_sec, 240);
  assert.strictEqual(putCall.body.heartbeat_sec, 180);
  assert.equal(putCall.body.service_tier, "priority");
  assert.equal(putCall.body.fallback.length, 1);
  assert.equal(putCall.body.fallback[0].effort, "max");
  assert.strictEqual(putCall.body.fallback[0].timeout_sec, 1800);
  assert.equal(putCall.body.fallback[0].service_tier, "flex");
  assert.equal(putCall.body.fallback[0].system_prompt, "hidden fallback prompt");
  assert.equal(putCall.body.fallback[0].custom_hidden, "keep-value");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_project_modal_release_isolation_and_clear_release_in_node():
    """Verify valid release ignores broken deploy JSON, and clear-release button emits clear_release=true."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));

const apiCalls = [];
const toasts = [];
let modalHtml = "";
let modalMount = null;
let confirmCalls = 0;

const toast = (msg, tone) => toasts.push({ msg, tone });
const closeModal = () => {};
const render = () => {};
const withBusy = (_btn, fn) => fn();
const confirmDialog = async () => { confirmCalls += 1; return true; };
async function api(url, opts = {}) {
  apiCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
  return { ok: true };
}

eval(source.slice(source.indexOf("function formatArgvLines("), source.indexOf("/* ==================== TAB 3: MEMORY")));

function mountProjectForm(proj, overrides = {}) {
  openProjectModal(proj);
  const clearBtn = { onclick: null };
  const clearHint = { classList: { toggle() {} } };
  const probeBtn = { onclick: null };
  const form = {
    id: { value: proj.id },
    label: { value: proj.label },
    repository: { value: proj.repository },
    default_branch: { value: "main" },
    default_workflow: { value: "standard_delivery" },
    aliases: { value: proj.id },
    stack: { value: "Python" },
    description: { value: "demo" },
    test_commands: { value: '["pytest","-k","not slow"]' },
    setup_commands: { value: "" },
    shared_links: { value: "[]" },
    sensitive_paths: { value: "" },
    release: { value: overrides.release ?? JSON.stringify(proj.release, null, 2), oninput: null },
    deploy: { value: overrides.deploy ?? '{"type":"none"}' },
    gi_enabled: { checked: false },
    gi_labels: { value: "devflow" },
    gi_title_prefix: { value: "[devflow]" },
    gi_ignore_labels: { value: "" },
    gi_allowed_authors: { value: "" },
    gi_poll_interval_sec: { value: "300" },
    gi_require_approval: { checked: true },
    gi_auto_close: { checked: true },
    gi_comment_on_issue: { checked: true },
    querySelector: () => ({ disabled: false }),
  };
  modalMount({
    querySelector: (sel) => {
      if (sel === "#proj-form") return form;
      if (sel === "#proj-cancel") return { onclick: null };
      if (sel === "#btn-probe") return probeBtn;
      if (sel === "#btn-clear-release") return clearBtn;
      if (sel === "#clear-release-hint") return clearHint;
      return null;
    },
  });
  return { form, clearBtn };
}

function openModal(_title, html, onMount) {
  modalHtml = html;
  modalMount = onMount;
}

(async () => {
  const proj = {
    id: "demo",
    label: "Demo",
    repository: "owner/demo",
    has_explicit_release: true,
    release: { default: "merge_only", recipes: { merge_only: { type: "none" } } },
    deploy: { type: "none" },
  };

  // 1. Valid release succeeds even when deploy textarea has invalid JSON
  const m1 = mountProjectForm(proj, { deploy: "{invalid json!!!" });
  assert.ok(modalHtml.includes('id="btn-clear-release"'));
  await m1.form.onsubmit({ preventDefault() {} });
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].url, "/api/projects/demo");
  assert.deepEqual(apiCalls[0].body.test_commands, [["pytest", "-k", "not slow"]]);
  assert.deepEqual(apiCalls[0].body.release, proj.release);
  assert.equal("deploy" in apiCalls[0].body, false);

  // 2. Clicking clear-release confirms, clears release textarea, and submits clear_release=true + deploy
  const m2 = mountProjectForm(proj, { deploy: '{"type":"command","commands":[["echo","ok"]]}' });
  await m2.clearBtn.onclick();
  assert.equal(confirmCalls, 1);
  assert.equal(m2.form.release.value, "");
  await m2.form.onsubmit({ preventDefault() {} });
  assert.equal(apiCalls.length, 2);
  assert.equal(apiCalls[1].body.clear_release, true);
  assert.deepEqual(apiCalls[1].body.deploy, { type: "command", commands: [["echo", "ok"]] });
  assert.equal("release" in apiCalls[1].body, false);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_models_tab_renders_pool_cooldowns_xss_safe_and_clears():
    js_path = STATIC / "app.js"
    script = r'''
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync(process.argv[1], "utf8");

function extractFn(name) {
  const start = src.indexOf(`async function ${name}(`);
  const altStart = start >= 0 ? start : src.indexOf(`function ${name}(`);
  assert.ok(altStart >= 0, `missing ${name}`);
  let depth = 0, i = src.indexOf("{", altStart);
  for (; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") { depth--; if (depth === 0) return src.slice(altStart, i + 1); }
  }
  throw new Error(`unclosed ${name}`);
}

const helpers = [
  extractFn("esc"),
  extractFn("fmtTime"),
  extractFn("fmtDuration"),
  extractFn("fmtTokens"),
  extractFn("fmtPct"),
  extractFn("renderModels"),
].join("\n\n");

eval(helpers);

const state = { tokenDays: "all", tokenView: "model", tab: "models", bots: [] };
const localStorage = { setItem() {} };
const apiCalls = [];
let confirmCalls = 0;
let renderCalls = 0;
let currentCooldowns = [];

async function api(url, opts = {}) {
  apiCalls.push({ url, method: opts.method || "GET" });
  if (url === "/api/roles") return {};
  if (url.startsWith("/api/metrics/tokens")) return { summary: {}, by_model: [], by_stage: [], by_project: [], top_tasks: [], has_estimated: false };
  if (url === "/api/metrics/tiers") return {};
  if (url === "/api/overview") return { feishu_enabled: true, proxy_configured: false, disk: { free: 1e10 }, worktree_count: 0, pool_cooldowns: currentCooldowns };
  return { ok: true, pool_cooldowns: [] };
}
async function confirmDialog() { confirmCalls++; return true; }
async function withBusy(_btn, fn) { return await fn(); }
function toast() {}
function render() { renderCalls++; }
function setHash() {}
function stopBoardPoll() {}
function openTaskDrawer() {}
function openBotModal() {}
function statusBadge(s) { return esc(s); }
function stageLabel(s) { return esc(s); }

let clearButtons = [];
let clearAllBtn = null;
const cleanWtBtn = { onclick: null };

function $(sel) {
  if (sel === "#btn-clean-wt") return cleanWtBtn;
  if (sel === "#btn-clear-all-cooldowns") return clearAllBtn;
  return null;
}
function $$(sel) {
  if (sel === "[data-clear-pool]") return clearButtons;
  return [];
}

(async () => {
  // 1. Healthy state (no active cooldowns)
  const c1 = { innerHTML: "" };
  currentCooldowns = [];
  clearButtons = [];
  clearAllBtn = null;
  await renderModels(c1);
  assert.ok(c1.innerHTML.includes("额度池熔断冷却"));
  assert.ok(c1.innerHTML.includes("全部正常"));
  assert.ok(!c1.innerHTML.includes("btn-clear-all-cooldowns"));

  // 2. Active cooldowns with XSS payload and colon pool key `agy:gemini`
  const c2 = { innerHTML: "" };
  currentCooldowns = [
    {
      pool_key: "agy:gemini",
      source_model: "gemini-4-carbon-high",
      reason: '429 <img src=x onerror=alert(1)> Resets in 2h',
      hit_at: "2026-04-15T06:00:00Z",
      cooldown_until: "2026-04-15T08:01:00Z",
      remaining_sec: 3660,
    },
  ];
  clearButtons = [{ dataset: { clearPool: "agy:gemini" }, onclick: null }];
  clearAllBtn = { onclick: null };
  await renderModels(c2);
  assert.ok(c2.innerHTML.includes("1 个冷却中"));
  assert.ok(c2.innerHTML.includes('data-clear-pool="agy:gemini"'));
  assert.ok(c2.innerHTML.includes("&lt;img src=x onerror=alert(1)&gt;"));
  assert.ok(!c2.innerHTML.includes("<img src=x"));

  // Click single clear -> DELETE /api/system/pool-cooldowns/agy%3Agemini
  apiCalls.length = 0;
  await clearButtons[0].onclick();
  assert.deepEqual(apiCalls, [{ url: "/api/system/pool-cooldowns/agy%3Agemini", method: "DELETE" }]);

  // Click clear all -> confirms and DELETE /api/system/pool-cooldowns
  apiCalls.length = 0;
  await clearAllBtn.onclick();
  assert.equal(confirmCalls, 1);
  assert.deepEqual(apiCalls, [{ url: "/api/system/pool-cooldowns", method: "DELETE" }]);
  assert.ok(renderCalls >= 2);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_project_modal_max_dev_concurrency_and_dev_queue_ui_in_node():
    """Verify openProjectModal renders/submits max_dev_concurrency and overview renders dev queue & slot-hold badges."""
    js_path = STATIC / "app.js"
    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function renderInlineMarkdown")));
eval(source.slice(source.indexOf("const STAGE_LABELS ="), source.indexOf("function fmtTokens(")));
assert.equal(stageLabel("queued"), "排队待规划");
assert.equal(stageLabel("dev_queued"), "排队待开发");

const apiCalls = [];
const toasts = [];
let modalHtml = "";
let modalMount = null;
const toast = (msg, tone) => toasts.push({ msg, tone });
const closeModal = () => {};
const render = () => {};
const withBusy = (_btn, fn) => fn();
const confirmDialog = async () => true;
async function api(url, opts = {}) {
  apiCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
  return { ok: true };
}
function openModal(_title, html, onMount) {
  modalHtml = html;
  modalMount = onMount;
}

eval(source.slice(source.indexOf("function formatArgvLines("), source.indexOf("/* ==================== TAB 3: MEMORY")));

(async () => {
  const proj = {
    id: "demo",
    label: "Demo",
    repository: "owner/demo",
    max_dev_concurrency: 1,
    deploy: { type: "none" },
  };
  openProjectModal(proj);
  assert.ok(modalHtml.includes('name="max_dev_concurrency"'));
  assert.ok(modalHtml.includes('value="1"'));

  const form = {
    id: { value: "demo" },
    label: { value: "Demo" },
    repository: { value: "owner/demo" },
    default_branch: { value: "main" },
    default_workflow: { value: "standard_delivery" },
    aliases: { value: "demo" },
    stack: { value: "Python" },
    description: { value: "" },
    test_commands: { value: "pytest" },
    setup_commands: { value: "" },
    shared_links: { value: "[]" },
    sensitive_paths: { value: "" },
    max_dev_concurrency: { value: "2" },
    release: { value: "", oninput: null },
    deploy: { value: '{"type":"none"}' },
    gi_enabled: { checked: false },
    gi_labels: { value: "devflow" },
    gi_title_prefix: { value: "[devflow]" },
    gi_ignore_labels: { value: "" },
    gi_allowed_authors: { value: "" },
    gi_poll_interval_sec: { value: "300" },
    gi_require_approval: { checked: true },
    gi_auto_close: { checked: true },
    gi_comment_on_issue: { checked: true },
    querySelector: () => ({ disabled: false }),
  };
  modalMount({
    querySelector: (sel) => {
      if (sel === "#proj-form") return form;
      if (sel === "#proj-cancel") return { onclick: null };
      if (sel === "#btn-probe") return { onclick: null };
      return null;
    },
  });
  await form.onsubmit({ preventDefault() {} });
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].body.max_dev_concurrency, 2);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)


def test_structured_cards_diff_header_models_policy_schedules_and_sync_all_in_node():
    """Verify structured review/test cards, full-lifecycle diff header, models health/policy, schedules modal, and sync-all in Node."""
    js_path = STATIC / "app.js"
    js = js_path.read_text(encoding="utf-8")
    assert "JSON.stringify(task.last_review" not in js
    assert "btn-sync-all-issues" in js
    assert "模型运行健康（含 429 限流）" in js
    assert "Pipeline 有效策略（只读）" in js

    script = r'''
const assert = require("node:assert/strict");
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");

eval(source.slice(source.indexOf("function esc("), source.indexOf("function fmtTime")));

const state = {
  tab: "tasks",
  drawerTaskId: "DF-1",
  drawerSub: "plan",
  drawerBodyRequest: 0,
  sse: null,
  tokenDays: "all",
  tokenView: "model",
  projects: [],
};
const body = { innerHTML: "" };
const content = { innerHTML: "" };
const nodes = { "#drawer-body": body, "#content": content, "#btn-clean-wt": {}, "#btn-add-sched": {} };
const $ = (sel) => nodes[sel] || null;
const $$ = () => [];
const fmtTime = (v) => String(v || "-");
const fmtDuration = (s) => `${Number(s || 0)}s`;
const fmtTokens = (v) => String(v || 0);
const fmtPct = (v) => ((Number(v || 0) * 100).toFixed(1) + "%");
const stageLabel = (s) => String(s || "");
const statusBadge = (s) => `<span>${esc(s)}</span>`;
const stopSSE = () => {};
const withBusy = (_b, fn) => fn();
const confirmDialog = async () => true;
const toast = () => {};
const render = () => {};
const openModal = () => {};
const openTaskDrawer = () => {};

let diffResp = null;
let overviewResp = null;
async function api(url) {
  if (url.endsWith("/diff")) return diffResp;
  if (url === "/api/roles") return {};
  if (url.startsWith("/api/metrics/tokens")) return { summary: {}, by_model: [], by_stage: [], by_project: [], top_tasks: [] };
  if (url === "/api/metrics/tiers") return {};
  if (url === "/api/overview") return overviewResp;
  if (url === "/api/schedules") return [];
  if (url === "/api/schedules/runs") return [{ id: 1, schedule_id: "s1", schedule_name: "每日巡检", schedule_mode: "inspect", status: "ok", task_id: "DF-9", summary: "## 正常\n- OK", started_at: "2026-12-25T01:00:00Z" }];
  if (url === "/api/projects") return [];
  throw new Error("unexpected url: " + url);
}

eval(source.slice(source.indexOf("async function renderDrawerBody"), source.indexOf("\n}", source.indexOf("function connectLogSSE")) + 2));
eval(source.slice(source.indexOf("async function renderSchedules"), source.indexOf("function openScheduleModal")));
eval(source.slice(source.indexOf("async function renderModels"), source.indexOf("/* ==================== BOOTSTRAP")));

(async () => {
  // 1. Plan subtab structured cards + XSS escaping
  state.drawerSub = "plan";
  await renderDrawerBody({
    id: "DF-1",
    request_text: "req",
    plan_md: "# Plan",
    plan: {
      title: "T",
      _review: {
        status: "revise",
        revised: true,
        model: "claude-opus-5-5-high",
        effort: "high",
        duration_sec: 12.3,
        summary: "Found <script>x</script>",
        issues: [{ severity: "major", point: "Fix bug", evidence: "a.py:1", suggestion: "Add guard" }],
        responses: ["[采纳] #1 fixed"],
      },
    },
    audit_review: {
      status: "changes_requested",
      final_verdict: "changes_requested",
      model_verdict: "approved",
      overridden_by_tests: true,
      test_passed: false,
      round: 1,
      model: "gpt-6.2-sol",
      summary: "model approved",
      blocking_issues: ["编排器独立测试未通过，禁止合并。"],
      non_blocking_notes: ["nice to have"],
    },
    release_review: {
      status: "ok",
      final_verdict: "ok",
      round: 2,
      model: "gpt-6.1-terra",
      summary: "all checks passed",
      acceptance_checks: ["pytest -v passed"],
    },
    test_runs: [
      { round: 1, stage: "DEVELOPING", passed: false, exit_code: 1, summary: "pytest failed", commands: [{ command: "pytest -v", exit_code: 1, passed: false }], output_tail: "AssertionError <img src=x>", at: "2026-12-25T01:00:00Z" },
    ],
  });
  assert.ok(body.innerHTML.includes("方案交叉复核"));
  assert.ok(body.innerHTML.includes("代码审计结论"));
  assert.ok(body.innerHTML.includes("发布前实测验收结论"));
  assert.ok(body.innerHTML.includes("编排器独立测试证据"));
  assert.ok(body.innerHTML.includes("编排器独立测试未通过，已强制否决"));
  assert.ok(body.innerHTML.includes("pytest -v passed"));
  assert.ok(!body.innerHTML.includes("<script>x</script>") && body.innerHTML.includes("&lt;script&gt;x&lt;/script&gt;"));
  assert.ok(!body.innerHTML.includes("<img src=x>") && body.innerHTML.includes("&lt;img src=x&gt;"));

  // 2. Diff subtab: available with untracked + binary + truncated
  state.drawerSub = "diff";
  diffResp = {
    available: true,
    source: "worktree_vs_base",
    range_label: "11111111..工作区",
    file_count: 3,
    lines_added: 10,
    lines_deleted: 2,
    truncated: true,
    binary_files: ["logo.png"],
    untracked_files: ["new.py"],
    diff: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+ok <script>1</script>\n",
  };
  await renderDrawerBody({ id: "DF-1", pr_url: "https://github.com/o/r/pull/5", pr_number: 5 });
  assert.ok(body.innerHTML.includes("工作区 vs 基线"));
  assert.ok(body.innerHTML.includes("11111111..工作区"));
  assert.ok(body.innerHTML.includes("含 1 个未跟踪新文件"));
  assert.ok(body.innerHTML.includes("logo.png"));
  assert.ok(body.innerHTML.includes("已安全截断展示"));
  assert.ok(!body.innerHTML.includes("<script>1</script>"));

  // 3. Diff subtab: unavailable with reason + PR link
  diffResp = { available: false, source: "unavailable", unavailable_reason: "合并提交归属无法核实" };
  await renderDrawerBody({ id: "DF-1", pr_url: "https://github.com/o/r/pull/5", pr_number: 5 });
  assert.ok(body.innerHTML.includes("合并提交归属无法核实"));
  assert.ok(body.innerHTML.includes("前往关联 PR #5"));

  // 4. Models page: health table with 429 + read-only policy with pending restart; also tolerates minimal overview
  overviewResp = {
    feishu_enabled: true,
    proxy_configured: false,
    disk: { free: 10e9 },
    worktree_count: 1,
    model_health: { "gpt-6.2-astra": { starts: 4, completions: 3, capacity_hits: 1, rate_limit_hits: 2, resumes: 1, failovers: 1 } },
    pipeline_policy: {
      require_plan_approval: true,
      max_rework: 2,
      merge_method: "squash",
      abort_on_empty_diff: true,
      abort_on_identical_diff: true,
      codex_backend: "app_server",
      plan_review: true,
      triage: true,
      issue_plan_concurrency: 2,
      issue_plan_concurrency_configured: 5,
      issue_plan_concurrency_pending_restart: true,
      escalation: { max_files_S: 3, max_lines_S: 120, max_files_M: 10, max_lines_M: 600 },
    },
  };
  await renderModels(content);
  assert.ok(content.innerHTML.includes("模型运行健康（含 429 限流）"));
  assert.ok(content.innerHTML.includes("Pipeline 有效策略（只读）"));
  assert.ok(content.innerHTML.includes("配置值 5，需重启生效"));

  // Minimal overview mock without model_health / pipeline_policy must not crash
  overviewResp = {};
  await renderModels(content);
  assert.ok(content.innerHTML.includes("暂无模型健康日志数据"));

  // 5. Schedules page renders schedule_name, clickable task_id, and summary button
  await renderSchedules(content);
  assert.ok(content.innerHTML.includes("每日巡检"));
  assert.ok(content.innerHTML.includes('data-sched-task-id="DF-9"'));
  assert.ok(content.innerHTML.includes('data-sched-summary-idx="0"'));

  // 6. Issue #43 frontend contracts: approve/blocker badges, cooldown data-tone=signal,
  // non-test override banner accuracy, and pending rebase_conflict/rebase_test_failed cards with audit_review present
  state.drawerSub = "plan";
  await renderDrawerBody({
    id: "DF-43-1",
    status: "NEEDS_USER",
    paused_stage: "DEVELOPING",
    request_text: "req",
    plan: {
      title: "Plan",
      _review: {
        status: "approve",
        summary: "ok",
        issues: [
          { severity: "blocker", point: "Critical blocker" },
          { severity: "major", point: "Major issue" },
          { severity: "minor", point: "Minor issue" },
          { severity: "info", point: "Info note" },
        ],
      },
    },
    audit_review: {
      status: "approved",
      final_verdict: "approved",
      model_verdict: "approved",
      round: 1,
      summary: "audit ok",
    },
    release_review: {
      status: "blocked",
      final_verdict: "blocked",
      model_verdict: "ok",
      source: "release_acceptance",
      acceptance_checks: [],
      summary: "blocked by empty checks",
    },
    last_review: {
      source: "rebase_conflict",
      status: "changes_requested",
      summary: "合并队列检测到与最新 main 存在冲突",
      blocking_issues: ["CONFLICT in app.js"],
    },
  });
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="ok">复核通过</span>'));
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="danger">阻断</span>'));
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="danger">重要</span>'));
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="signal">建议</span>'));
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="idle">提示</span>'));
  assert.ok(body.innerHTML.includes("未提供实测验收执行证据，编排器护栏已拦截"));
  assert.ok(!body.innerHTML.includes("编排器独立测试未通过，已强制否决"));
  assert.ok(body.innerHTML.includes("代码审计结论"));
  assert.ok(body.innerHTML.includes("合并队列冲突拦截"));
  assert.ok(body.innerHTML.includes("CONFLICT in app.js"));

  // Also test explicit override_reason + rebase_test_failed card + pass/approved backward compat
  await renderDrawerBody({
    id: "DF-43-2",
    status: "DEVELOPING",
    request_text: "req2",
    plan: { _review: { status: "pass", summary: "legacy pass" } },
    audit_review: { status: "approved", final_verdict: "approved", round: 1, summary: "ok" },
    release_review: {
      status: "blocked",
      final_verdict: "blocked",
      model_verdict: "ok",
      source: "release_acceptance",
      override_reason: "未提供实测验收执行证据（acceptance_checks 为空），编排器护栏已拦截",
      acceptance_checks: [],
    },
    last_review: {
      source: "rebase_test_failed",
      status: "changes_requested",
      summary: "自动 rebase 后测试失败",
    },
  });
  assert.ok(body.innerHTML.includes('<span class="badge" data-tone="ok">复核通过</span>'));
  assert.ok(body.innerHTML.includes("未提供实测验收执行证据（acceptance_checks 为空），编排器护栏已拦截"));
  assert.ok(body.innerHTML.includes("Rebase 后测试拦截"));

  // Plain-language user_brief shown prominently with XSS escaping; technical plan & cross-review collapsed in <details>
  await renderDrawerBody({
    id: "DF-UB-1",
    status: "AWAITING_GO",
    request_text: "原始需求文本",
    plan_md: "## 技术方案\n改动 `devflow/pipeline.py`",
    plan: {
      title: "通俗方案标题",
      summary: "技术摘要",
      user_brief: "我们会在页面顶部新增一个开关，方便随时查看状态。<script>alert(1)</script>",
      _review: {
        status: "approve",
        model: "claude-opus-5-5-high",
        summary: "技术复核通过",
        issues: [{ severity: "minor", point: "devflow/pipeline.py 小建议" }],
      },
    },
  });
  assert.ok(body.innerHTML.includes("方案说明"));
  assert.ok(body.innerHTML.includes("我们会在页面顶部新增一个开关"));
  assert.ok(!body.innerHTML.includes("<script>alert(1)</script>"));
  assert.ok(body.innerHTML.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(body.innerHTML.includes('<details class="tech-plan-details">'));
  assert.ok(!body.innerHTML.includes('<details class="tech-plan-details" open'));
  const detailsIdx = body.innerHTML.indexOf('<details class="tech-plan-details">');
  const briefIdx = body.innerHTML.indexOf("我们会在页面顶部新增一个开关");
  const techIdx = body.innerHTML.indexOf("devflow/pipeline.py");
  const revIdx = body.innerHTML.indexOf("技术复核通过");
  assert.ok(briefIdx > 0 && briefIdx < detailsIdx);
  assert.ok(techIdx > detailsIdx && revIdx > detailsIdx);

  // Legacy task without user_brief falls back without collapsing into tech-plan-details
  await renderDrawerBody({
    id: "DF-UB-LEGACY",
    status: "AWAITING_GO",
    request_text: "旧任务需求",
    plan_md: "## 旧方案正文",
    plan: { title: "旧标题", summary: "旧摘要" },
  });
  assert.ok(!body.innerHTML.includes('class="user-brief-card"'));
  assert.ok(!body.innerHTML.includes('<details class="tech-plan-details">'));
  assert.ok(body.innerHTML.includes("旧方案正文"));

  // DONE task with user_brief + full engineering cards: user_brief first, plain progress card visible without CLI details,
  // both tech-plan-details and tech-exec-details collapsed by default
  await renderDrawerBody({
    id: "DF-DONE-LAYERED",
    status: "DONE",
    request_text: "把方案页改成大白话置顶",
    plan_md: "## 技术方案\n修改 `devflow/static/app.js`",
    merged_sha: "abcdef1234567890",
    release_status: "succeeded",
    release_plan: { recipe: "legacy", trigger: "after_merge", params: {} },
    release_result: { ok: true, summary: "git -C /opt/app pull --ff-only origin main" },
    token_usage: {
      totals: { total_tokens: 12000, non_cached_tokens: 4000, cache_hit_rate: 0.6 },
      by_stage: [{ stage: "dev", total_tokens: 12000, non_cached_tokens: 4000, share_pct: 100 }],
    },
    audit_review: {
      stage: "AUDITING",
      final_verdict: "approved",
      summary: "PLAN_SCHEMA 与 build_plan_prompt 改动审计通过",
    },
    release_review: {
      stage: "RELEASING",
      final_verdict: "ok",
      summary: "实测验收通过",
      release_note: "打开方案页即可直接看到大白话说明。<img src=x onerror=alert(9)>",
      acceptance_checks: ["pytest -v (rc=0)"],
    },
    test_runs: [
      { round: 1, stage: "AUDITING", passed: true, exit_code: 0, summary: "all green", commands: [{ command: "pytest -v", exit_code: 0, passed: true }] },
    ],
    plan: {
      title: "方案页通俗化",
      summary: "技术摘要",
      user_brief: "打开任务后，最上方会直接展示通俗易懂的方案说明和进展。",
      _review: { status: "approve", summary: "交叉复核通过", issues: [] },
    },
  });
  const doneHtml = body.innerHTML;
  const ubFieldIdx = doneHtml.indexOf('class="field user-brief-field"');
  const progressIdx = doneHtml.indexOf('class="plain-progress-card"');
  const reqIdx = doneHtml.indexOf("<label>原始需求</label>");
  const techPlanIdx = doneHtml.indexOf('<details class="tech-plan-details">');
  const techExecIdx = doneHtml.indexOf('<details class="tech-exec-details">');
  assert.ok(ubFieldIdx >= 0 && ubFieldIdx < progressIdx && progressIdx < reqIdx && reqIdx < techPlanIdx && techPlanIdx < techExecIdx);
  assert.ok(!doneHtml.includes('<details class="tech-plan-details" open'));
  assert.ok(!doneHtml.includes('<details class="tech-exec-details" open'));
  assert.ok(doneHtml.includes("自动测试已通过"));
  assert.ok(doneHtml.includes("代码审查已通过"));
  assert.ok(doneHtml.includes("上线验收已通过"));
  assert.ok(doneHtml.includes("已自动发布上线"));
  assert.ok(doneHtml.includes("&lt;img src=x onerror=alert(9)&gt;"));
  assert.ok(!doneHtml.includes("<img src=x onerror=alert(9)>"));
  // Above-the-fold plain progress card must not leak raw CLI commands or rc=0
  const aboveFoldHtml = doneHtml.slice(0, techPlanIdx);
  assert.ok(!aboveFoldHtml.includes("pytest -v"));
  assert.ok(!aboveFoldHtml.includes("git -C"));
  assert.ok(!aboveFoldHtml.includes("rc=0"));
  // All engineering cards are inside tech-exec-details
  const execSectionHtml = doneHtml.slice(techExecIdx);
  assert.ok(execSectionHtml.includes("各环节 Token 占比"));
  assert.ok(execSectionHtml.includes("发布计划与执行结果"));
  assert.ok(execSectionHtml.includes("代码审计结论"));
  assert.ok(execSectionHtml.includes("发布前实测验收结论"));
  assert.ok(execSectionHtml.includes("编排器独立测试证据"));

  // AWAITING_RELEASE with passing checks keeps tech-exec-details collapsed
  await renderDrawerBody({
    id: "DF-AWAIT-REL-1",
    status: "AWAITING_RELEASE",
    request_text: "等待发布",
    merged_sha: "112233445566",
    release_status: "awaiting",
    audit_review: { stage: "AUDITING", final_verdict: "approved", summary: "ok" },
    release_review: { stage: "RELEASING", final_verdict: "ok", summary: "ok" },
    test_runs: [{ round: 1, stage: "AUDITING", passed: true, exit_code: 0, summary: "ok", commands: [] }],
    plan: { title: "待发布", summary: "s", user_brief: "代码已准备好，等你确认后上线。" },
  });
  assert.ok(body.innerHTML.includes("代码已合并，等待确认发布"));
  assert.ok(body.innerHTML.includes('<details class="tech-exec-details">'));
  assert.ok(!body.innerHTML.includes('<details class="tech-exec-details" open'));

  // Non-DONE task with failure/blocking auto-expands <details class="tech-exec-details" open>
  for (const failedCase of [
    {
      id: "DF-FAIL-TEST",
      status: "DEVELOPING",
      request_text: "test fail",
      plan: { title: "t", summary: "s", user_brief: "通俗说明" },
      test_runs: [{ round: 1, stage: "AUDITING", passed: false, exit_code: 1, summary: "failed", commands: [] }],
    },
    {
      id: "DF-FAIL-AUDIT",
      status: "NEEDS_USER",
      request_text: "audit reject",
      plan: { title: "t", summary: "s", user_brief: "通俗说明" },
      audit_review: { stage: "AUDITING", final_verdict: "changes_requested", summary: "需要修复" },
    },
    {
      id: "DF-FAIL-REL",
      status: "RELEASE_FAILED",
      request_text: "rel fail",
      release_status: "failed",
      release_result: { ok: false, error: "deploy failed" },
      plan: { title: "t", summary: "s", user_brief: "通俗说明" },
    },
    {
      id: "DF-FAIL-CONFLICT",
      status: "DEVELOPING",
      request_text: "merge conflict",
      last_review: { source: "merge_conflict", status: "changes_requested", summary: "冲突需解决" },
      plan: { title: "t", summary: "s", user_brief: "通俗说明" },
    },
  ]) {
    await renderDrawerBody(failedCase);
    assert.ok(
      body.innerHTML.includes('<details class="tech-exec-details" open>'),
      `expected tech-exec-details open for ${failedCase.id}`,
    );
  }

  // Pool cooldown badge uses data-tone="signal" instead of undefined data-tone="warn"
  overviewResp = {
    feishu_enabled: true,
    proxy_configured: false,
    disk: { free: 10e9 },
    worktree_count: 0,
    pool_cooldowns: [
      { pool_key: "pool-a", source_model: "gpt-5", reason: "429", cooldown_until: "2026-12-28T06:00:00Z", remaining_sec: 120 },
    ],
  };
  await renderModels(content);
  assert.ok(content.innerHTML.includes('<span class="badge" data-tone="signal">1 个冷却中</span>'));
  assert.ok(!content.innerHTML.includes('data-tone="warn"'));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
'''
    subprocess.run(["node", "-e", script, str(js_path)], check=True)
