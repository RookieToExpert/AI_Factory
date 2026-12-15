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
    collapsed = ".kanban.is-terminal-collapsed"
    assert 'class="column-title"' in js
    assert ".terminal-column .column-header{white-space:nowrap}" in css
    rules = re.findall(re.escape(collapsed) + r"[^{}]*\{([^}]*)}", css)
    for rule in rules:
        assert "vertical-rl" not in rule
        assert "flex-direction:column" not in rule
        assert "grid-template-columns" not in rule
    assert ".column-header #toggle-terminal{min-height:22px" in css
    assert ".terminal-body{display:grid;grid-template-rows:1fr;opacity:1;visibility:visible" in css
    assert "transition:grid-template-rows 180ms ease,opacity 180ms ease,visibility 180ms" in css
    assert collapsed + " .terminal-body{grid-template-rows:0fr;opacity:0;visibility:hidden}" in css
    assert "@media(prefers-reduced-motion:reduce){.terminal-body{transition:none}}" in css
    for minimum in (190, 240):
        assert f"grid-template-columns:repeat(5,minmax({minimum}px,1fr))" in css
    for token in ("is-terminal", "is-terminal-collapsed", "column-footer", "list-toolbar", "data-status-filter", "page-next", "kanbanTerminalCollapsed", "kanbanTerminalLimit"):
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
    """List URLs must use a query delimiter and remain accepted by the API."""
    js_path = STATIC / "app.js"
    script = r'''
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("function buildTaskListUrl");
const end = source.indexOf("\nconst initialHash", start);
eval(source.slice(start, end));
const cases = [
  buildTaskListUrl({scope: "active", limit: 200, offset: 200}),
  buildTaskListUrl({scope: "terminal", limit: 5}),
  buildTaskListUrl({limit: 20, offset: 0}),
  buildTaskListUrl({limit: 20, offset: 20, scope: "terminal", projectId: "demo", q: "fix bug"}),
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


def test_render_tasks_list_and_kanban_paths_in_node():
    """Exercise renderTasks with a tiny DOM/API harness, including empty pages."""
    js_path = STATIC / "app.js"
    script = r'''
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("async function renderTasks");
const end = source.indexOf("\nasync function openTaskDrawer", start);
const state = {tab: "tasks", taskRequest: 0, viewMode: "list", statusFilter: "all", projectFilter: "", taskSearch: "", listPage: 2, listPageSize: 2, kanbanTerminalCollapsed: false, kanbanTerminalLimit: 10, projects: []};
let responses = [], calls = 0;
let board = {projects: []};
const notices = [];
const terminalLimits = [];
const toast = (message, tone) => notices.push({message, tone});
let busyButton;
const withBusy = (button, action) => {
  busyButton = button;
  return runWithBusy(button, action);
};
const runWithBusy = eval("(" + source.slice(source.indexOf("function withBusy("), source.indexOf("const overlayStack")) + ")");
const storage = new Map();
const localStorage = {setItem(key, value){storage.set(key, value);}};
const esc = (v) => String(v ?? "");
const fmtTime = () => "now";
const statusBadge = () => "";
const openTaskDrawer = async () => {};
const TAB_TITLES = {};
const scheduleBoardPoll = () => {};
eval(source.slice(source.indexOf("let renderLoadingTimer"), source.indexOf("function stopBoardPoll")));
const $$ = () => [];
eval(source.slice(source.indexOf("function buildTaskListUrl"), source.indexOf("\nconst initialHash")));
const document = {activeElement: null};
const elements = new Map();
const window = {location: {search: ""}};
function $(selector) {
  if (selector === "#content") return current;
  if (selector === "#page-title") return {};
  const html = current.innerHTML + [...elements.values()].map(el => el.innerHTML).join("");
  if (selector !== "#content" && !html.includes(`id="${selector.slice(1)}"`)) return null;
  if (!elements.has(selector)) elements.set(selector, {dataset:{}, innerHTML:"", setAttribute(){}, removeAttribute(){}, insertAdjacentHTML(){}, classList:{toggle(){}}});
  return elements.get(selector);
}
async function api(url) {
  if (url.startsWith("/api/board?")) return board;
  if (!url.startsWith("/api/tasks?limit=")) throw new Error(url);
  if (!calls) await new Promise(resolve => setTimeout(resolve, 240));
  calls++;
  const params = new URL(url, "http://localhost").searchParams;
  if (params.get("scope") === "terminal") terminalLimits.push(params.get("limit"));
  const response = responses.shift();
  if (response instanceof Error) throw response;
  return response;
}
eval(source.slice(start, end));
const current = {innerHTML: "", get firstChild() { return this.innerHTML || null; }};
(async () => {
  responses = [{total: 0, items: []},];
  await render();
  if (!current.innerHTML.includes("task-search") || !$("#tasks-body").innerHTML.includes("暂无匹配任务") || state.listPage !== 2) throw new Error("empty list path");
  responses = [{total: 1, items: [{id:"T1", status:"DONE", request_text:"ok", project_id:"p", updated_at:""}]}];
  const search = $("#task-search");
  search.value = "unfinished";
  document.activeElement = search;
  const shell = current.innerHTML;
  state.listPage = 1;
  await applyBoardSnapshot({projects: []});
  if (current.innerHTML !== shell || $("#tasks-body").innerHTML.includes("task-search") ||
      $("#task-search") !== search || search.value !== "unfinished" || document.activeElement !== search)
    throw new Error("poll replaced search field");
  if (!$("#tasks-body").innerHTML.includes("T1") || !$("#tasks-body").innerHTML.includes("page-next")) throw new Error("non-empty list path");
  responses = [{total: 5, items: []}, {total: 5, items: [{id:"T2", status:"DONE", request_text:"ok", project_id:"p", updated_at:""}]}];
  state.listPage = 4; await renderTasks(current);
  if (state.listPage !== 3 || !$("#tasks-body").innerHTML.includes("T2")) throw new Error("page clamp path");
  state.viewMode = "kanban"; state.listPage = 1;
  responses = [{total: 0, items: []}, {total: 0, items: []}];
  await renderTasks(current);
  if (!$("#tasks-body").innerHTML.includes("kanban")) throw new Error("kanban path");
  if (!$("#tasks-body").innerHTML.includes('aria-expanded="true">折叠</button>')) throw new Error("expanded toggle");
  if (!$("#tasks-body").innerHTML.includes('class="terminal-body" aria-hidden="false">')) throw new Error("expanded body");
  state.kanbanTerminalCollapsed = true;
  responses = [{total: 0, items: []}, {total: 16, items: []}];
  await applyBoardSnapshot(state.lastBoard);
  for (const token of ['aria-controls="terminal-body"', 'id="terminal-body" class="terminal-body" aria-hidden="true" inert>', 'is-terminal-collapsed', 'class="column-title">已结束', 'id="toggle-terminal"', 'aria-label="展开已结束列"', 'aria-expanded="false">展开</button>']) {
    if (!$("#tasks-body").innerHTML.includes(token)) throw new Error("missing " + token);
  }
  const button = $("#toggle-terminal");
  const classes = new Set(["is-terminal-collapsed"]);
  const grid = {classList:{toggle(name) {
    if (classes.delete(name)) return false;
    classes.add(name);
    return true;
  }}};
  button.closest = selector => selector === ".kanban" ? grid : null;
  button.setAttribute = (key, value) => {button[key] = value;};
  const terminalBody = $("#terminal-body");
  terminalBody.setAttribute = (key, value) => {terminalBody[key] = value;};
  const body = $("#tasks-body").innerHTML;
  for (const collapsed of [false, true]) {
    button.onclick();
    const action = collapsed ? "展开" : "折叠";
    if (state.kanbanTerminalCollapsed !== collapsed || classes.has("is-terminal-collapsed") !== collapsed ||
        storage.get("devflow-kanban-terminal-collapsed") !== (collapsed ? "1" : "0") ||
        terminalBody.inert !== collapsed || terminalBody["aria-hidden"] !== String(collapsed) ||
        button.textContent !== action || button["aria-expanded"] !== String(!collapsed) ||
        button["aria-label"] !== action + "已结束列" || $("#tasks-body").innerHTML !== body)
      throw new Error("in-place toggle failed");
  }
  const more = $("#load-terminal");
  const kanbanShell = current.innerHTML;
  responses = [{total: 0, items: []}, new Error("HTTP 500")];
  const failedLoad = more.onclick();
  if (state.kanbanTerminalLimit !== 10) throw new Error("pending limit committed");
  await failedLoad;
  if (notices.length !== 1 || notices[0].tone !== "error" || !notices[0].message.includes("HTTP 500") ||
      state.kanbanTerminalLimit !== 10 || $("#tasks-body").innerHTML !== body || current.innerHTML !== kanbanShell)
    throw new Error("failed load lost state or error feedback");
  eval(source.slice(source.indexOf("async function refreshTasksBoard"), source.indexOf('document.addEventListener("visibilitychange"')));
  let finishLoad;
  responses = [{total: 0, items: []}, new Promise(resolve => { finishLoad = resolve; })];
  const retry = more.onclick();
  document.visibilityState = "visible";
  state.boardSeq = 0;
  state.boardScopeKey = "*";
  state.boardVersion = "before-load";
  board = {projects: [], version: "after-load"};
  const beforePoll = calls;
  await refreshTasksBoard(true);
  if (calls !== beforePoll || state.boardVersion !== "before-load") throw new Error("poll superseded load");
  finishLoad({total: 1, items: [{id:"T3",status:"DONE"}]});
  await retry;
  if (busyButton !== more || state.kanbanTerminalLimit !== 20 || current.innerHTML !== kanbanShell ||
      !$("#tasks-body").innerHTML.includes("T3")) throw new Error("load more snapshot failed");
  if (terminalLimits.slice(-2).join(",") !== "20,20") throw new Error("retry skipped a page");
  if (calls !== 12) throw new Error("unexpected request count " + calls);
  responses = [{total: 0, items: []}, {total: 1, items: [{id:"T4",status:"DONE"}]}];
  await refreshTasksBoard(true);
  if (state.boardVersion !== "after-load" || terminalLimits.pop() !== "20" ||
      !$("#tasks-body").innerHTML.includes("T4")) throw new Error("deferred poll did not catch up");

  const active = {total: 0, items: []};
  const terminalPage = id => ({total: 35, items: [{id, status: "DONE"}]});
  state.projectFilter = "first";
  state.kanbanTerminalLimit = 10;
  responses = [active, terminalPage("FIRST")];
  await renderTasks(current);
  let finishOld;
  responses = [active, new Promise(resolve => { finishOld = resolve; })];
  const oldLoad = $("#load-terminal").onclick();

  state.projectFilter = "second";
  elements.clear(); // A full render replaces the previous project's DOM nodes.
  board = {projects: [], version: "second-1"};
  responses = [active, terminalPage("SECOND")];
  await render();
  board = {projects: [], version: "second-2"};
  responses = [active, terminalPage("UPDATED")];
  await refreshTasksBoard(true);
  if (state.boardVersion !== "second-2" || !$("#tasks-body").innerHTML.includes("UPDATED"))
    throw new Error("old load blocked new project's poll");
  responses = [active, terminalPage("MORE")];
  await $("#load-terminal").onclick();
  finishOld(terminalPage("STALE"));
  await oldLoad;
  if (state.kanbanTerminalLimit !== 20 || terminalLimits.pop() !== "20" ||
      state.boardVersion !== "second-2" || !$("#tasks-body").innerHTML.includes("MORE"))
    throw new Error("old load interfered with new project's load");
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
    # 1. Drawer has Token 明细 tab and both deep-link allowlists include "tokens"
    assert 'data-sub="tokens"' in html
    assert js.count('["plan", "logs", "diff", "events", "tokens"]') == 2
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
})();
'''
    subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True)
