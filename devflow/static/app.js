const state = {
  tab: localStorage.getItem("devflow-tab") || "tasks",
  theme: localStorage.getItem("devflow-theme") || document.documentElement.dataset.theme || (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"),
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
  historyPageSize: 20,
  historyRequest: 0,
  memSub: "global",
  memKey: "",
  auth: { authenticated: false, auth_required: false, is_local: true, lan_urls: [] },
  projects: [],
  bots: [],
  pendingEditBotId: null,
  workflows: [],
  drawerTaskId: null,
  drawerSub: "plan",
  sse: null,
  rawLogs: false,
  autoScroll: true,
  selectedLogFile: "",
  logCursor: null,
  scheduleMeta: null,
  agentsMdRaw: false,
  boardVersion: "",
  boardTimer: null,
  liveTickTimer: null,
  boardInFlight: false,
  boardSeq: 0,
  boardScopeKey: "",
  activeTaskCount: 0,
  queuedTaskCount: 0,
  drawerRequest: 0,
  drawerRenderRequest: 0,
  drawerPendingPolls: new Set(),
  drawerBodyRequest: 0,
  drawerDrafts: new Map(),
  drawerSignature: "",
  drawerEventId: 0,
  lastBoard: null,
  tokenDays: ["all", "1", "7", "30"].includes(localStorage.getItem("devflow-token-days")) ? localStorage.getItem("devflow-token-days") : "all",
  tokenView: ["model", "stage", "project", "tasks"].includes(localStorage.getItem("devflow-token-view")) ? localStorage.getItem("devflow-token-view") : "model",
};

const ICONS = {
  workbench: '<rect x="3" y="4" width="18" height="5" rx="1"/><rect x="3" y="12" width="8" height="8" rx="1"/><rect x="13" y="12" width="8" height="8" rx="1"/>',
  history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/>',
  kanban: '<path d="M3 4h5v16H3zm10 0h5v10h-5zm10 0h-5v16h5z"/>',
  folder: '<path d="M3 6h7l2 2h9v12H3z"/>',
  bot: '<rect x="4" y="6" width="16" height="13" rx="2"/><path d="M8 3v3m8-3v3M8 11h.01M16 11h.01M9 15h6"/>',
  workflow: '<circle cx="5" cy="5" r="2"/><circle cx="19" cy="19" r="2"/><path d="M7 5h5a4 4 0 0 1 4 4v6a4 4 0 0 0 4 4"/>',
  book: '<path d="M4 4h12a4 4 0 0 1 4 4v12H8a4 4 0 0 0-4 4z"/><path d="M8 4v16"/>',
  clock: '<circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/>',
  cpu: '<rect x="5" y="5" width="14" height="14" rx="2"/><path d="M9 9h6v6H9zM9 2v3m6-3v3m0 14v3m-6-3v3M2 9h3m-3 6h3m14 0h3m-3-6h3"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14-4L4 9m0-4v4h4M4 13a8 8 0 0 0 14 4l2-2m0 4v-4h-4"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32 1.41-1.41"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  terminal: '<path d="m4 17 6-5-6-5M12 19h8"/>',
  arrowRight: '<path d="M5 12h14m-6-6 6 6-6 6"/>',
  sortAsc: '<path d="M12 19V5m-5 5 5-5 5 5"/>',
  sortDesc: '<path d="M12 5v14m-5-5 5 5 5-5"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
};
function icon(name) { return `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[name] || ""}</svg>`; }
const STATUS_META = {
  QUEUED: ["排队中", "idle"],
  PLANNING: ["规划中", "run"], DEVELOPING: ["开发中", "run"], AUDITING: ["审计中", "run"], RELEASING: ["发布中", "run"],
  AWAITING_GO: ["等待批准", "signal"], AWAITING_RELEASE: ["待发布", "signal"], NEEDS_USER: ["需要介入", "signal"],
  DONE: ["已完成", "ok"], FAILED: ["失败", "danger"], RELEASE_FAILED: ["发布失败", "danger"], CANCELLED: ["已取消", "idle"],
  RELEASE_DESIGN: ["发布方案起草", "idle"], SCHEDULE: ["定时巡检", "idle"],
};
const TERMINAL_STATES = new Set(["DONE", "FAILED", "RELEASE_FAILED", "CANCELLED"]);
function statusBadge(status) { const [label, tone] = STATUS_META[status] || [status, "idle"]; return `<span class="badge" data-tone="${tone}" title="${esc(status)}">${esc(label)}</span>`; }

function parseHash(value = window.location.hash) {
  const raw = String(value || "").trim();
  const stripped = raw.replace(/^#\/?/, "");
  if (!stripped) return { hasHash: false, tab: null, invalid: false };
  const parts = stripped.split("/").filter(Boolean).map((part) => {
    try { return decodeURIComponent(part); } catch { return ""; }
  });
  if (!parts.length) return { hasHash: false, tab: null, invalid: false };
  if (parts[0] === "tasks" && parts[1]) {
    if (SAFE_TASK_ID_RE.test(parts[1])) {
      const sub = KNOWN_DRAWER_SUBS.has(parts[2]) ? parts[2] : "plan";
      return { hasHash: true, tab: "tasks", taskId: parts[1], sub, invalid: false };
    }
    return { hasHash: true, tab: "tasks", invalid: true };
  }
  if (KNOWN_TABS.has(parts[0])) {
    return { hasHash: true, tab: parts[0], invalid: false };
  }
  return { hasHash: true, tab: "tasks", invalid: true };
}
const KNOWN_TABS = new Set(["tasks", "history", "projects", "bots", "workflows", "memory", "schedules", "models"]);
const KNOWN_DRAWER_SUBS = new Set(["plan", "logs", "diff", "events", "tokens"]);
const SAFE_TASK_ID_RE = /^[A-Za-z0-9_.-]+$/;
function setHash(route) { window.location.hash = `/${String(route).replace(/^\//, "")}`; }
function localDateBoundsToUtc(dateFrom, dateTo) {
  const parseLocal = (raw, addDays = 0) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(raw || "").trim());
    if (!m) return undefined;
    const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + addDays, 0, 0, 0, 0);
    if (Number.isNaN(dt.getTime())) return undefined;
    return dt.toISOString().replace(/\.\d{3}Z$/, "Z");
  };
  return {
    tsFrom: dateFrom ? parseLocal(dateFrom, 0) : undefined,
    tsTo: dateTo ? parseLocal(dateTo, 1) : undefined,
  };
}
function buildTaskListUrl({ limit = 20, offset = 0, paged = 1, scope, status, statuses, projectId, q, query, days, dateFrom, dateTo, tsFrom, tsTo, sort, order } = {}) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset), paged: String(paged) });
  if (scope) params.set("scope", scope);
  if (status || statuses) params.set("status", status || statuses);
  if (projectId) params.set("project_id", projectId);
  if (q || query) params.set("q", q || query);
  if (days) params.set("days", String(days));
  if (tsFrom) params.set("ts_from", tsFrom);
  else if (dateFrom) params.set("date_from", dateFrom);
  if (tsTo) params.set("ts_to", tsTo);
  else if (dateTo) params.set("date_to", dateTo);
  if (sort) params.set("sort", sort);
  if (order) params.set("order", order);
  return `/api/tasks?${params}`;
}
function resolveInitialRoute(hashValue = window.location.hash, searchValue = window.location.search, storedTab = localStorage.getItem("devflow-tab")) {
  const hashRoute = parseHash(hashValue);
  if (hashRoute.taskId) {
    return { tab: "tasks", taskId: hashRoute.taskId, sub: hashRoute.sub, normalizeUrl: false };
  }
  const query = new URLSearchParams(searchValue || "");
  const qTask = query.get("task");
  if (qTask && SAFE_TASK_ID_RE.test(qTask)) {
    const qSub = query.get("sub");
    return { tab: "tasks", taskId: qTask, sub: KNOWN_DRAWER_SUBS.has(qSub) ? qSub : "plan", normalizeUrl: false };
  }
  if (hashRoute.hasHash) {
    return { tab: hashRoute.invalid ? "tasks" : hashRoute.tab, taskId: null, sub: "plan", normalizeUrl: Boolean(hashRoute.invalid) };
  }
  if (storedTab && KNOWN_TABS.has(storedTab)) {
    return { tab: storedTab, taskId: null, sub: "plan", normalizeUrl: false };
  }
  return { tab: "tasks", taskId: null, sub: "plan", normalizeUrl: false };
}
const initialHash = parseHash();

const TAB_TITLES = {
  tasks: "工作台",
  history: "任务历史",
  projects: "项目中心",
  bots: "Bot 中心",
  workflows: "工作流编排",
  memory: "记忆与规范",
  schedules: "定时任务",
  models: "模型与系统",
};

const STATUS_BADGE = {
  QUEUED: "badge-idle",
  PLANNING: "badge-accent",
  AWAITING_GO: "badge-warn",
  AWAITING_RELEASE: "badge-warn",
  DEVELOPING: "badge-accent",
  AUDITING: "badge-accent",
  RELEASING: "badge-accent",
  NEEDS_USER: "badge-warn",
  DONE: "badge-ok",
  FAILED: "badge-danger",
  RELEASE_FAILED: "badge-danger",
  CANCELLED: "badge-danger",
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

function renderInlineMarkdown(text) {
  let html = esc(text);
  const code = [];
  html = html.replace(/`([^`\n]+)`/g, (_match, value) => {
    const token = `\u0000MD_CODE_${code.length}\u0000`;
    code.push(`<code>${value}</code>`);
    return token;
  });
  html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  html = html.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
  html = html.replace(/\[([^\]]+)\]\(([^)\s]+(?:\s+[^)]*)?)\)/g, (_match, label, url) => {
    const target = String(url).trim();
    const safe = /^(?:https?:\/\/|\/|#)/i.test(target) ? target : "#";
    return `<a href="${esc(safe)}" target="_blank" rel="noopener">${label}</a>`;
  });
  return html.replace(/\u0000MD_CODE_(\d+)\u0000/g, (_match, index) => code[Number(index)]);
}

function markdownTableRow(line) {
  const value = String(line).trim().replace(/^\|/, "").replace(/\|$/, "");
  return value.split("|").map((cell) => cell.trim());
}

function isMarkdownTableSeparator(line) {
  const cells = markdownTableRow(line);
  return cells.length > 0 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function isMarkdownTableRow(line) {
  const value = String(line).trim();
  if (!value.includes("|")) return false;
  const cells = markdownTableRow(value);
  return cells.length > 1 || (value.startsWith("|") && value.endsWith("|"));
}

function renderMarkdown(md) {
  const lines = String(md ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();
    if (/^\s*```/.test(raw)) {
      const block = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        block.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      out.push(`<pre class="md-code"><code>${esc(block.join("\n"))}${block.length ? "\n" : ""}</code></pre>`);
      continue;
    }
    if (!trimmed) {
      i += 1;
      continue;
    }
    const heading = raw.match(/^\s*(#{1,4})\s+(.+?)\s*#*\s*$/);
    if (heading) {
      const level = heading[1].length + 1;
      out.push(`<h${level}>${renderInlineMarkdown(heading[2])}</h${level}>`);
      i += 1;
      continue;
    }
    if (/^\s*(?:\*\s*){3,}$/.test(raw) || /^\s*(?:-\s*){3,}$/.test(raw) || /^\s*(?:_\s*){3,}$/.test(raw)) {
      out.push("<hr>");
      i += 1;
      continue;
    }
    if (isMarkdownTableRow(raw) && i + 1 < lines.length && isMarkdownTableSeparator(lines[i + 1])) {
      const header = markdownTableRow(raw);
      i += 2;
      const rows = [];
      while (i < lines.length && isMarkdownTableRow(lines[i]) && lines[i].trim()) {
        rows.push(markdownTableRow(lines[i]));
        i += 1;
      }
      out.push(`<div class="md-table-wrap"><table><thead><tr>${header.map((cell) => `<th>${renderInlineMarkdown(cell)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${header.map((_cell, index) => `<td>${renderInlineMarkdown(row[index] || "")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    const unordered = raw.match(/^\s*[-*+]\s+(.+)$/);
    const ordered = raw.match(/^\s*\d+[.)]\s+(.+)$/);
    if (unordered || ordered) {
      const tag = ordered ? "ol" : "ul";
      const items = [];
      while (i < lines.length) {
        const match = lines[i].match(tag === "ol" ? /^\s*\d+[.)]\s+(.+)$/ : /^\s*[-*+]\s+(.+)$/);
        if (!match) break;
        items.push(`<li>${renderInlineMarkdown(match[1])}</li>`);
        i += 1;
      }
      out.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }
    if (/^\s*>\s?/.test(raw)) {
      const quote = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        quote.push(renderInlineMarkdown(lines[i].replace(/^\s*>\s?/, "")));
        i += 1;
      }
      out.push(`<blockquote>${quote.join("<br>")}</blockquote>`);
      continue;
    }
    const paragraph = [raw.trim()];
    i += 1;
    while (i < lines.length && lines[i].trim() && !/^\s*```/.test(lines[i]) && !/^\s*(?:#{1,4})\s+/.test(lines[i]) && !/^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s?)/.test(lines[i]) && !(isMarkdownTableRow(lines[i]) && i + 1 < lines.length && isMarkdownTableSeparator(lines[i + 1]))) {
      paragraph.push(lines[i].trim());
      i += 1;
    }
    out.push(`<p>${renderInlineMarkdown(paragraph.join(" "))}</p>`);
  }
  return `<div class="md-view">${out.join("")}</div>`;
}

function fmtTime(iso) {
  if (!iso) return "-";
  try {
    return new Date(iso).toLocaleString("zh-CN", { hour12: false });
  } catch {
    return iso;
  }
}

function fmtDuration(sec) {
  if (sec === null || sec === undefined || sec === "") return "—";
  const n = Number(sec);
  if (!Number.isFinite(n) || n < 0) return "—";
  const total = Math.round(n);
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60);
  const remSec = total % 60;
  if (mins < 60) return `${mins}m ${String(remSec).padStart(2, "0")}s`;
  const hrs = Math.floor(mins / 60);
  const remMin = mins % 60;
  return `${hrs}h ${String(remMin).padStart(2, "0")}m`;
}

function taskDisplayTitle(t) {
  if (!t) return "";
  const candidates = [t.display_title, t.title, t.plan?.title, t.request_text, t.id];
  for (const c of candidates) {
    const text = String(c || "").trim();
    if (text) return text;
  }
  return "";
}

const STAGE_LABELS = {
  queued: "排队待规划",
  dev_queued: "排队待开发",
  triage: "需求分诊",
  plan: "方案规划",
  plan_review: "方案复核",
  dev: "代码开发",
  audit: "代码审计",
  release: "验收发布",
  release_design: "发布方案起草",
  inspect: "定时巡检",
  other: "其他",
};

function stageLabel(stage) {
  const key = String(stage || "other");
  return Object.prototype.hasOwnProperty.call(STAGE_LABELS, key) ? STAGE_LABELS[key] : key;
}

function fmtTokens(value) {
  const n = Number(value || 0);
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(Math.round(n));
}

function fmtPct(rate) {
  const r = Number(rate || 0);
  if (!Number.isFinite(r) || r <= 0) return "0.0%";
  return (r * 100).toFixed(1) + "%";
}

let toastTimer = null;
function toast(msg, tone = "info") {
  const el = $("#toast");
  el.textContent = msg;
  el.dataset.tone = tone;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), tone === "error" ? 5000 : 2800);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401) {
    resetSessionState({ preserveUrl: true });
    showLogin();
    throw new Error("需要输入局域网访问令牌登录");
  }
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { error: text };
  }
  if (!res.ok) {
    const error = new Error(data.error || `HTTP ${res.status}`);
    error.status = res.status;
    throw error;
  }
  return data;
}

function applyTheme() {
  document.documentElement.dataset.theme = state.theme;
  document.documentElement.style.colorScheme = state.theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = state.theme === "light" ? "#f6f5f1" : "#0f1011";
}

function mountIcons() {
  $$("[data-icon]").forEach((el) => { el.innerHTML = icon(el.dataset.icon); });
}

function withBusy(button, action) {
  if (!button || button.disabled) return Promise.resolve();
  const label = button.innerHTML;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.insertAdjacentHTML("afterbegin", '<span class="spinner" aria-hidden="true"></span>');
  let result;
  try { result = action(); } catch (error) { button.innerHTML = label; button.disabled = false; button.removeAttribute("aria-busy"); return Promise.reject(error); }
  return Promise.resolve(result).finally(() => { button.innerHTML = label; button.disabled = false; button.removeAttribute("aria-busy"); });
}

const overlayStack = [];
const FOCUSABLE = "a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex='-1'])";
function openOverlay(el, returnFocus = document.activeElement) {
  const existing = overlayStack.findIndex((entry) => entry.el === el);
  if (existing < 0) overlayStack.push({ el, returnFocus });
  el.classList.remove("hidden");
  if (existing < 0) {
    const target = el.querySelector(FOCUSABLE) || el;
    target.focus();
  }
}
function closeOverlay(el) {
  const index = overlayStack.findIndex((entry) => entry.el === el);
  const entry = index >= 0 ? overlayStack.splice(index, 1)[0] : null;
  el.classList.add("hidden");
  if (entry?.returnFocus?.focus) entry.returnFocus.focus();
}
function closeTopOverlay() {
  const entry = overlayStack[overlayStack.length - 1];
  if (!entry) return false;
  if (entry.el.id === "confirm-backdrop") $("#confirm-cancel").click();
  else if (entry.el.id === "modal-backdrop") closeModal();
  else closeDrawer();
  return true;
}

function confirmDialog(message, options = {}) {
  return new Promise((resolve) => {
    const backdrop = $("#confirm-backdrop"); const ok = $("#confirm-ok"); const cancel = $("#confirm-cancel");
    $("#confirm-message").textContent = message; ok.dataset.variant = options.danger === false ? "primary" : "danger";
    const finish = (value) => { closeOverlay(backdrop); ok.onclick = cancel.onclick = null; resolve(value); };
    ok.onclick = () => finish(true); cancel.onclick = () => finish(false); openOverlay(backdrop);
  });
}

function showLogin() {
  $("#login-overlay").classList.remove("hidden");
}

function hideLogin() {
  $("#login-overlay").classList.add("hidden");
}

function openModal(title, html, onMount) {
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = html;
  openOverlay($("#modal-backdrop"));
  if (onMount) onMount($("#modal-body"));
}

function closeModal() {
  closeOverlay($("#modal-backdrop"));
  $("#modal-body").innerHTML = "";
}

function bindBackdropDismiss(backdrop, onDismiss, root = typeof document !== "undefined" ? document : null) {
  if (!backdrop || typeof onDismiss !== "function") return () => {};
  const usePointer = (typeof window !== "undefined" && "PointerEvent" in window) || typeof PointerEvent !== "undefined";
  const downEvent = usePointer ? "pointerdown" : "mousedown";
  const upEvent = usePointer ? "pointerup" : "mouseup";
  const listenerTarget = root && typeof root.addEventListener === "function" ? root : backdrop;
  let pointerDownOnBackdrop = false;
  let pointerUpOnBackdrop = false;

  const isPrimaryEvent = (e) => (e.button == null || e.button === 0) && e.isPrimary !== false;
  const reset = () => {
    pointerDownOnBackdrop = false;
    pointerUpOnBackdrop = false;
  };
  const onDown = (e) => {
    if (!isPrimaryEvent(e)) {
      reset();
      return;
    }
    pointerDownOnBackdrop = e.target === backdrop;
    pointerUpOnBackdrop = false;
  };
  const onUp = (e) => {
    if (!isPrimaryEvent(e)) {
      reset();
      return;
    }
    pointerUpOnBackdrop = e.target === backdrop;
  };
  const onClick = (e) => {
    const shouldDismiss = pointerDownOnBackdrop && pointerUpOnBackdrop && e.target === backdrop;
    reset();
    if (shouldDismiss) onDismiss();
  };

  listenerTarget.addEventListener(downEvent, onDown, true);
  listenerTarget.addEventListener(upEvent, onUp, true);
  if (usePointer) listenerTarget.addEventListener("pointercancel", reset, true);
  backdrop.addEventListener("click", onClick);

  return () => {
    listenerTarget.removeEventListener(downEvent, onDown, true);
    listenerTarget.removeEventListener(upEvent, onUp, true);
    if (usePointer) listenerTarget.removeEventListener("pointercancel", reset, true);
    backdrop.removeEventListener("click", onClick);
  };
}

function stopSSE() {
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
}

function closeDrawer({ syncUrl = true } = {}) {
  stopSSE();
  state.drawerTaskId = null;
  closeOverlay($("#drawer"));
  $("#drawer-backdrop").classList.add("hidden");
  if (syncUrl) {
    const url = new URL(window.location.href);
    url.searchParams.delete("task");
    url.searchParams.delete("sub");
    url.hash = state.tab && state.tab !== "tasks" ? `#/${encodeURIComponent(state.tab)}` : "";
    window.history.replaceState({}, "", url);
  }
}

function resetSessionState({ preserveUrl = false } = {}) {
  stopSSE();
  if (typeof stopBoardPoll === "function") stopBoardPoll();
  if (typeof stopLiveTicker === "function") stopLiveTicker();
  state.auth.authenticated = false;
  state.drawerTaskId = null;
  state.drawerSub = "plan";
  state.selectedLogFile = "";
  state.logCursor = null;
  state.lastBoard = null;
  state.boardVersion = "";
  state.boardScopeKey = "";
  state.activeTaskCount = 0;
  state.queuedTaskCount = 0;
  state.projects = [];
  state.bots = [];
  state.workflows = [];
  state.scheduleMeta = null;
  if (state.drawerDrafts && typeof state.drawerDrafts.clear === "function") state.drawerDrafts.clear();
  state.drawerSignature = "";
  state.drawerEventId = 0;
  const modalBackdrop = $("#modal-backdrop");
  if (modalBackdrop && !modalBackdrop.classList.contains("hidden")) closeModal();
  const confirmBackdrop = $("#confirm-backdrop");
  if (confirmBackdrop && !confirmBackdrop.classList.contains("hidden")) closeOverlay(confirmBackdrop);
  const drawer = $("#drawer");
  if (drawer && !drawer.classList.contains("hidden")) {
    closeDrawer({ syncUrl: !preserveUrl });
  } else if (!preserveUrl) {
    const url = new URL(window.location.href);
    url.searchParams.delete("task");
    url.searchParams.delete("sub");
    window.history.replaceState({}, "", url);
  }
  const content = $("#content");
  if (content) content.innerHTML = "";
  if ($("#drawer-title")) $("#drawer-title").textContent = "";
  if ($("#drawer-meta")) $("#drawer-meta").textContent = "";
  if ($("#drawer-actions")) $("#drawer-actions").innerHTML = "";
  if ($("#drawer-body")) $("#drawer-body").innerHTML = "";
  if ($("#modal-body")) $("#modal-body").innerHTML = "";
}

async function loadAuthAndChrome() {
  try {
    const auth = await api("/api/auth/status");
    state.auth = auth;
    const lanHtml = (auth.lan_urls || [])
      .map((u) => `<div><code>${esc(u)}</code></div>`)
      .join("");
    $("#lan-box").innerHTML = `<div class="muted">访问地址</div>${lanHtml}`;
    $("#btn-logout").classList.toggle("hidden", !auth.auth_required);
    if (auth.auth_required && !auth.authenticated) {
      $("#health-badge").textContent = "待登录";
      $("#health-badge").className = "badge badge-warn";
      showLogin();
      return false;
    }
    hideLogin();
    $("#health-badge").textContent = "服务在线";
    $("#health-badge").className = "badge badge-ok";
    return true;
  } catch (err) {
    $("#health-badge").textContent = "连接异常";
    $("#health-badge").className = "badge badge-danger";
    return false;
  }
}

let renderLoadingTimer = null;
async function render() {
  if (typeof KNOWN_TABS !== "undefined" && !KNOWN_TABS.has(state.tab)) state.tab = "tasks";
  $$("#nav button").forEach((b) => { const active = b.dataset.tab === state.tab; b.classList.toggle("active", active); b.setAttribute("aria-current", active ? "page" : "false"); });
  $("#page-title").textContent = TAB_TITLES[state.tab] || "DevFlow";
  const content = $("#content");
  clearTimeout(renderLoadingTimer);
  content.innerHTML = "";
  renderLoadingTimer = setTimeout(() => { if (!content.firstChild) content.innerHTML = '<div class="card skeleton" aria-label="加载中"></div>'; }, 200);
  try {
    if (state.tab === "tasks") await renderTasks(content);
    else if (state.tab === "history") await renderHistory(content);
    else if (state.tab === "projects") await renderProjects(content);
    else if (state.tab === "bots") await renderBots(content);
    else if (state.tab === "workflows") await renderWorkflows(content);
    else if (state.tab === "memory") await renderMemory(content);
    else if (state.tab === "schedules") await renderSchedules(content);
    else if (state.tab === "models") await renderModels(content);
    else { state.tab = "tasks"; await renderTasks(content); }
  } catch (err) {
    content.innerHTML = `<div class="card"><div class="error-text">加载失败：${esc(err.message)}</div></div>`;
  } finally {
    clearTimeout(renderLoadingTimer);
    if (state.tab === "tasks") scheduleBoardPoll();
    else { stopBoardPoll(); stopLiveTicker(); }
  }
}

function stopLiveTicker() {
  if (state.liveTickTimer) { clearInterval(state.liveTickTimer); state.liveTickTimer = null; }
}

function syncLiveTicker() {
  stopLiveTicker();
  if (state.tab !== "tasks") return;
  const liveNodes = $$("[data-live-started]").filter((el) => el.dataset && el.dataset.liveStarted);
  if (!liveNodes.length) return;
  const tick = () => {
    const now = Date.now();
    const nodes = $$("[data-live-started]");
    let activeCount = 0;
    nodes.forEach((el) => {
      const startedIso = el.dataset?.liveStarted;
      if (!startedIso) return;
      const startedMs = Date.parse(startedIso);
      if (!Number.isFinite(startedMs)) return;
      activeCount += 1;
      const base = Number(el.dataset.baseElapsed || 0);
      const sec = Math.max(0, base + (now - startedMs) / 1000);
      el.textContent = fmtDuration(sec);
    });
    if (!activeCount) stopLiveTicker();
  };
  state.liveTickTimer = setInterval(tick, 1000);
}

function stopBoardPoll() {
  if (state.boardTimer) { clearTimeout(state.boardTimer); state.boardTimer = null; }
}

function scheduleBoardPoll() {
  stopBoardPoll();
  if (state.tab !== "tasks" || document.visibilityState !== "visible" || !state.auth.authenticated) return;
  const drawerTask = (state.lastBoard?.tasks || []).find((task) => task.id === state.drawerTaskId);
  const drawerOpen = state.drawerTaskId && !document.querySelector('#drawer.hidden') && (!drawerTask || !TERMINAL_STATES.has(drawerTask.status));
  const active = state.activeTaskCount > 0 || state.queuedTaskCount > 0 || drawerOpen;
  state.boardTimer = setTimeout(() => refreshTasksBoard(true), active ? 2000 : 5000);
}

async function refreshTasksBoard(silent = false) {
  if (state.boardInFlight || state.tab !== "tasks" || document.visibilityState !== "visible") return;
  state.boardInFlight = true;
  const seq = ++state.boardSeq;
  try {
    const scopeKey = state.projectFilter || "*";
    if (state.boardScopeKey !== scopeKey) { state.boardScopeKey = scopeKey; state.boardVersion = ""; }
    const scope = state.projectFilter ? `&project_id=${encodeURIComponent(state.projectFilter)}` : "";
    if (!$("#tasks-body")) state.boardVersion = "";
    const data = await api(`/api/board?limit=120${scope}${state.boardVersion ? `&since=${encodeURIComponent(state.boardVersion)}` : ""}`);
    if (seq !== state.boardSeq || state.tab !== "tasks" || scopeKey !== (state.projectFilter || "*")) return;
    if (!data.unchanged) {
      mountTasksShell($("#content"));
      await applyBoardSnapshot(data);
      if (state.drawerTaskId) await refreshDrawer({ silent: true });
    }
    const badge = $("#health-badge");
    if (badge && state.auth.authenticated) { badge.textContent = "服务在线"; badge.className = "badge badge-ok"; }
  } catch (_err) {
    const badge = $("#health-badge");
    if (badge) { badge.textContent = "连接异常"; badge.className = "badge badge-danger"; }
  } finally {
    state.boardInFlight = false;
    scheduleBoardPoll();
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") refreshTasksBoard(true); else stopBoardPoll();
});
let focusRefreshTimer = null;
window.addEventListener("focus", () => {
  clearTimeout(focusRefreshTimer);
  focusRefreshTimer = setTimeout(() => refreshTasksBoard(true), 100);
});

const BOT_CLI_OPTIONS = ["agy", "codex", "claude"];
const BOT_EFFORT_OPTIONS = ["low", "medium", "high", "xhigh", "max"];
const BOT_MODE_OPTIONS = ["read_only", "workspace_write"];

function buildSelectOptions(values, selected) {
  const cur = String(selected ?? "").trim();
  const list = cur && !values.includes(cur) ? [...values, cur] : values;
  return list.map((v) => `<option value="${esc(v)}" ${cur === v ? "selected" : ""}>${esc(v)}</option>`).join("");
}

function parseOptionalPosInt(rawValue, label) {
  const str = String(rawValue ?? "").trim();
  if (!str) return null;
  if (!/^\d+$/.test(str)) throw new Error(`${label}必须为正整数`);
  const num = Number(str);
  if (!Number.isSafeInteger(num) || num <= 0) throw new Error(`${label}必须大于 0`);
  return num;
}

function buildBotPayload(formValues, fallbackRows, isEdit) {
  const model = String(formValues.model ?? "").trim();
  if (!model || /\s/.test(model)) throw new Error("主模型不能为空且不能包含空白字符");
  const cli = String(formValues.cli ?? "").trim();
  const effort = String(formValues.effort ?? "").trim();
  const mode = String(formValues.mode ?? "").trim();
  const payload = {
    name: String(formValues.name ?? "").trim(),
    description: String(formValues.description ?? "").trim(),
    cli,
    model,
    effort,
    mode,
    service_tier: String(formValues.service_tier ?? "").trim(),
    timeout_sec: parseOptionalPosInt(formValues.timeout_sec, "总超时"),
    idle_timeout_sec: parseOptionalPosInt(formValues.idle_timeout_sec, "静默超时"),
    heartbeat_sec: parseOptionalPosInt(formValues.heartbeat_sec, "心跳间隔"),
    system_prompt: String(formValues.system_prompt ?? ""),
    fallback: (Array.isArray(fallbackRows) ? fallbackRows : []).map((row, idx) => {
      // Note: fallback entries returned by the API include inherited parent parameters
      // materialized as explicit values; preserving all keys via object spread ensures
      // no advanced or hidden attributes are dropped on round-trip.
      const item = { ...row };
      const fbCli = String(item.cli ?? "").trim();
      const fbModel = String(item.model ?? "").trim();
      const fbEffort = String(item.effort ?? "").trim();
      if (!fbCli) throw new Error(`备选链第 ${idx + 1} 行 CLI 不能为空`);
      if (!fbModel || /\s/.test(fbModel)) throw new Error(`备选链第 ${idx + 1} 行模型不能为空且不能包含空白字符`);
      if (!fbEffort) throw new Error(`备选链第 ${idx + 1} 行 Effort 不能为空`);
      item.cli = fbCli;
      item.model = fbModel;
      item.effort = fbEffort;
      for (const [k, label] of [
        ["timeout_sec", `备选链第 ${idx + 1} 行总超时`],
        ["idle_timeout_sec", `备选链第 ${idx + 1} 行静默超时`],
        ["heartbeat_sec", `备选链第 ${idx + 1} 行心跳间隔`],
      ]) {
        if (Object.prototype.hasOwnProperty.call(item, k)) {
          const parsed = parseOptionalPosInt(item[k], label);
          if (parsed === null) item[k] = null;
          else item[k] = parsed;
        }
      }
      if (Object.prototype.hasOwnProperty.call(item, "service_tier")) {
        item.service_tier = String(item.service_tier ?? "").trim();
      }
      return item;
    }),
  };
  if (!isEdit) {
    payload.id = String(formValues.id ?? "").trim();
  }
  return payload;
}

function formatAccessLabel(access) {
  if (access === "workspace_write") return "可写";
  if (access === "read_only") return "只读";
  if (access === "blocked") return "已阻断（配置冲突）";
  return String(access || "-");
}

function workflowExecBadge(status, label) {
  const isExec = status === "executable";
  const text = label || (isExec ? "当前执行链路" : "规划/受限（未接入自动交付）");
  return `<span class="badge ${isExec ? "badge-ok" : "badge-warn"}">${esc(text)}</span>`;
}

async function renderBots(container) {
  const bots = await api("/api/bots");
  state.bots = bots;
  container.innerHTML = `<div class="toolbar"><button id="btn-add-bot" class="btn btn-primary">+ 添加 Bot</button></div><div class="grid">${bots.map((b) => {
    const reqAccess = b.required_access || b.mode;
    const effAccess = b.effective_access || b.mode;
    const fbCount = Array.isArray(b.fallback) ? b.fallback.length : 0;
    const tierBadge = b.service_tier ? `<span class="badge" data-tone="run">tier: ${esc(b.service_tier)}</span>` : "";
    const conflictHtml = b.access_conflict
      ? `<div class="bot-access-alert bot-access-conflict small">配置冲突：开发阶段要求可写（workspace_write），当前配置为只读（read_only），进入开发阶段前将被阻断。</div>`
      : (b.id === "release" && b.mode === "read_only"
        ? `<div class="bot-access-alert bot-access-warn small">兼容提示：发布前验收需要在隔离 worktree 写入临时产物，建议改为 workspace_write。</div>`
        : (b.mode !== effAccess
          ? `<div class="bot-access-alert bot-access-note small">提示：该阶段实际只读执行（配置为 ${esc(b.mode)} 不会放开写入权限）。</div>`
          : ""));
    return `<article class="card card-stack"><div class="card-body"><div class="task-top"><h3>${esc(b.name || b.id)}</h3><span class="badge">${esc(b.id)}</span></div><p class="muted">${esc(b.description || "")}</p><div class="mono small">${esc(b.cli)} · ${esc(b.model)} · ${esc(b.effort)}</div><div class="muted small bot-access-line">阶段要求：${esc(formatAccessLabel(reqAccess))} · 实际执行：${esc(formatAccessLabel(effAccess))}</div><div class="bot-card-meta"><span class="badge">${esc(b.mode)}</span><span class="badge">备选链 ${fbCount} 条</span>${tierBadge}<span class="badge">${b.has_feishu_binding ? "Feishu 已绑定" : "Feishu 未绑定"}</span></div>${conflictHtml}</div><div class="card-actions"><button class="btn btn-sm" data-edit-bot="${esc(b.id)}">编辑</button>${b.id !== "supervisor" ? `<button class="btn btn-sm btn-danger" data-delete-bot="${esc(b.id)}">删除</button>` : ""}</div></article>`;
  }).join("")}</div>`;
  $("#btn-add-bot").onclick = () => openBotModal();
  $$('[data-edit-bot]').forEach((el) => { el.onclick = () => openBotModal(bots.find((b) => b.id === el.dataset.editBot)); });
  $$('[data-delete-bot]').forEach((el) => { el.onclick = async () => { if (!(await confirmDialog("确定删除这个 Bot？", { danger: true }))) return; return withBusy(el, async () => { try { await api(`/api/bots/${encodeURIComponent(el.dataset.deleteBot)}`, { method: "DELETE" }); toast("Bot 已删除"); render(); } catch (e) { toast(e.message, "error"); } }); }; });
  if (state.pendingEditBotId) {
    const targetId = state.pendingEditBotId;
    state.pendingEditBotId = null;
    const targetBot = bots.find((b) => b.id === targetId);
    if (targetBot) openBotModal(targetBot);
  }
}

function openBotModal(bot = {}) {
  const isEdit = Boolean(bot && bot.id);
  const b = bot || {};
  const fallbackRows = (Array.isArray(b.fallback) ? b.fallback : []).map((f) => ({ ...f }));
  const defaultMode = b.mode || ((b.id === "dev" || b.id === "release") ? "workspace_write" : "read_only");
  const renderFallbackRowsHtml = () => {
    if (!fallbackRows.length) {
      return `<div class="muted small fb-empty">暂无备选模型，点击右上角「+ 添加备选模型」配置回退链。</div>`;
    }
    return fallbackRows.map((row, idx) => {
      const hasAdv = Boolean(row.service_tier || row.timeout_sec || row.idle_timeout_sec || row.heartbeat_sec);
      return `<div class="fb-row" data-fb-index="${idx}">
        <div class="fb-row-main">
          <select class="fb-cli" data-fb-field="cli" aria-label="备选 CLI">${buildSelectOptions(BOT_CLI_OPTIONS, row.cli || "codex")}</select>
          <input class="fb-model" data-fb-field="model" value="${esc(row.model || "")}" placeholder="模型名称" aria-label="备选模型" required>
          <select class="fb-effort" data-fb-field="effort" aria-label="备选 Effort">${buildSelectOptions(BOT_EFFORT_OPTIONS, row.effort || "high")}</select>
          <div class="fb-row-controls">
            <button type="button" class="btn btn-sm" data-fb-up="${idx}" ${idx === 0 ? "disabled" : ""} title="上移">上移</button>
            <button type="button" class="btn btn-sm" data-fb-down="${idx}" ${idx === fallbackRows.length - 1 ? "disabled" : ""} title="下移">下移</button>
            <button type="button" class="btn btn-sm btn-danger" data-fb-del="${idx}" title="删除">删除</button>
          </div>
        </div>
        <details class="fb-advanced">
          <summary class="small muted">高级参数${hasAdv ? "（已设置）" : ""}</summary>
          <div class="fb-adv-grid">
            <label class="field"><span>总超时 (s)</span><input type="number" min="1" data-fb-field="timeout_sec" value="${esc(row.timeout_sec ?? "")}" placeholder="继承角色"></label>
            <label class="field"><span>静默超时 (s)</span><input type="number" min="1" data-fb-field="idle_timeout_sec" value="${esc(row.idle_timeout_sec ?? "")}" placeholder="继承角色"></label>
            <label class="field"><span>心跳间隔 (s)</span><input type="number" min="1" data-fb-field="heartbeat_sec" value="${esc(row.heartbeat_sec ?? "")}" placeholder="继承角色"></label>
            <label class="field"><span>Service Tier</span><input data-fb-field="service_tier" value="${esc(row.service_tier ?? "")}" placeholder="继承角色"></label>
          </div>
        </details>
      </div>`;
    }).join("");
  };

  openModal(isEdit ? `编辑 Bot：${b.id}` : "添加 Bot", `
    <form id="bot-form" class="bot-modal-form">
      <div class="bot-form-section">
        <div class="form-section-title">身份信息</div>
        <div class="field-row">
          <div class="field"><label>Bot ID</label><input name="id" value="${esc(b.id || "")}" ${isEdit ? "readonly" : "required"} placeholder="小写字母/数字/-/_"></div>
          <div class="field"><label>显示名称</label><input name="name" value="${esc(b.name || "")}" placeholder="留空默认使用 ID"></div>
        </div>
        <div class="field"><label>描述</label><textarea name="description" rows="2">${esc(b.description || "")}</textarea></div>
      </div>

      <div class="bot-form-section">
        <div class="form-section-title">执行配置</div>
        <div class="field-row">
          <div class="field"><label>CLI</label><select name="cli">${buildSelectOptions(BOT_CLI_OPTIONS, b.cli || "agy")}</select></div>
          <div class="field"><label>Effort</label><select name="effort">${buildSelectOptions(BOT_EFFORT_OPTIONS, b.effort || "medium")}</select></div>
        </div>
        <div class="field"><label>主模型</label><input name="model" value="${esc(b.model || "")}" required placeholder="例如：gpt-6.2-astra"></div>
        <div class="field-row">
          <div class="field"><label>工作模式</label><select name="mode">${buildSelectOptions(BOT_MODE_OPTIONS, defaultMode)}</select></div>
          <div class="field"><label>Service Tier（可选）</label><input name="service_tier" value="${esc(b.service_tier || "")}" placeholder="例如：priority / flex，留空默认"></div>
        </div>
      </div>

      <div class="bot-form-section">
        <div class="form-section-title">超时设置</div>
        <div class="bot-timeout-grid">
          <div class="field"><label>总超时 (s)</label><input name="timeout_sec" type="number" min="1" value="${esc(b.timeout_sec ?? "")}" placeholder="默认 1200"></div>
          <div class="field"><label>静默超时 (s)</label><input name="idle_timeout_sec" type="number" min="1" value="${esc(b.idle_timeout_sec ?? "")}" placeholder="默认 180"></div>
          <div class="field"><label>心跳间隔 (s)</label><input name="heartbeat_sec" type="number" min="1" value="${esc(b.heartbeat_sec ?? "")}" placeholder="默认 180"></div>
        </div>
      </div>

      <div class="bot-form-section">
        <div class="fb-section-head">
          <div class="form-section-title" style="margin:0">备选模型链（Fallback）</div>
          <button type="button" id="btn-add-fallback" class="btn btn-sm">+ 添加备选模型</button>
        </div>
        <div id="bot-fallback-list" class="fb-list">${renderFallbackRowsHtml()}</div>
      </div>

      <div class="bot-form-section">
        <div class="form-section-title">系统提示词</div>
        <div class="field"><textarea name="system_prompt" rows="3" placeholder="可选，追加到该角色的系统提示词">${esc(b.system_prompt || "")}</textarea></div>
      </div>

      <div class="toolbar-group" style="justify-content:flex-end">
        <button type="button" class="btn" id="bot-cancel">取消</button>
        <button class="btn btn-primary" type="submit">保存并热生效</button>
      </div>
    </form>
  `, (body) => {
    const form = body.querySelector("#bot-form");
    const fbListEl = body.querySelector("#bot-fallback-list");
    const addFbBtn = body.querySelector("#btn-add-fallback");
    const cancelBtn = body.querySelector("#bot-cancel");
    if (cancelBtn) cancelBtn.onclick = closeModal;

    const syncFallbackInputsToState = () => {
      if (!fbListEl || typeof fbListEl.querySelectorAll !== "function") return;
      fbListEl.querySelectorAll(".fb-row").forEach((rowEl) => {
        const idx = Number(rowEl.dataset?.fbIndex);
        if (!Number.isInteger(idx) || !fallbackRows[idx]) return;
        rowEl.querySelectorAll("[data-fb-field]").forEach((ctrl) => {
          const key = ctrl.dataset.fbField;
          const val = ctrl.value;
          if (key === "timeout_sec" || key === "idle_timeout_sec" || key === "heartbeat_sec") {
            if (String(val ?? "").trim() === "") {
              if (Object.prototype.hasOwnProperty.call(fallbackRows[idx], key)) fallbackRows[idx][key] = "";
            } else {
              fallbackRows[idx][key] = val;
            }
          } else if (key === "service_tier") {
            if (String(val ?? "").trim() === "") {
              if (Object.prototype.hasOwnProperty.call(fallbackRows[idx], key)) fallbackRows[idx][key] = "";
            } else {
              fallbackRows[idx][key] = val;
            }
          } else {
            fallbackRows[idx][key] = val;
          }
        });
      });
    };

    const bindFallbackHandlers = () => {
      if (!fbListEl || typeof fbListEl.querySelectorAll !== "function") return;
      fbListEl.querySelectorAll("[data-fb-up]").forEach((btn) => {
        btn.onclick = () => {
          syncFallbackInputsToState();
          const idx = Number(btn.dataset.fbUp);
          if (idx > 0 && idx < fallbackRows.length) {
            [fallbackRows[idx - 1], fallbackRows[idx]] = [fallbackRows[idx], fallbackRows[idx - 1]];
            redrawFallbacks();
          }
        };
      });
      fbListEl.querySelectorAll("[data-fb-down]").forEach((btn) => {
        btn.onclick = () => {
          syncFallbackInputsToState();
          const idx = Number(btn.dataset.fbDown);
          if (idx >= 0 && idx + 1 < fallbackRows.length) {
            [fallbackRows[idx], fallbackRows[idx + 1]] = [fallbackRows[idx + 1], fallbackRows[idx]];
            redrawFallbacks();
          }
        };
      });
      fbListEl.querySelectorAll("[data-fb-del]").forEach((btn) => {
        btn.onclick = () => {
          syncFallbackInputsToState();
          const idx = Number(btn.dataset.fbDel);
          if (idx >= 0 && idx < fallbackRows.length) {
            fallbackRows.splice(idx, 1);
            redrawFallbacks();
          }
        };
      });
    };

    const redrawFallbacks = () => {
      if (!fbListEl) return;
      fbListEl.innerHTML = renderFallbackRowsHtml();
      bindFallbackHandlers();
    };

    bindFallbackHandlers();
    if (addFbBtn) {
      addFbBtn.onclick = () => {
        syncFallbackInputsToState();
        fallbackRows.push({ cli: form.cli?.value || "codex", model: "", effort: "high" });
        redrawFallbacks();
      };
    }

    form.onsubmit = (e) => {
      e.preventDefault();
      const submit = form.querySelector("[type=submit]");
      return withBusy(submit, async () => {
        try {
          syncFallbackInputsToState();
          const payload = buildBotPayload(
            {
              id: form.id?.value,
              name: form.name?.value,
              description: form.description?.value,
              cli: form.cli?.value,
              model: form.model?.value,
              effort: form.effort?.value,
              mode: form.mode?.value,
              service_tier: form.service_tier?.value,
              timeout_sec: form.timeout_sec?.value,
              idle_timeout_sec: form.idle_timeout_sec?.value,
              heartbeat_sec: form.heartbeat_sec?.value,
              system_prompt: form.system_prompt?.value,
            },
            fallbackRows,
            isEdit,
          );
          await api(isEdit ? `/api/bots/${encodeURIComponent(b.id)}` : "/api/bots", {
            method: isEdit ? "PUT" : "POST",
            body: JSON.stringify(payload),
          });
          closeModal();
          toast("Bot 已保存并热生效");
          render();
        } catch (err) {
          toast("保存失败：" + err.message, "error");
        }
      });
    };
  });
}

async function renderWorkflows(container) {
  const workflows = await api("/api/workflows");
  state.workflows = workflows;
  container.innerHTML = `<div class="toolbar"><button id="btn-add-workflow" class="btn btn-primary">+ 新建工作流</button></div><div class="grid">${workflows.map((w) => {
    const execStatus = w.execution_status || (w.id === "standard_delivery" ? "executable" : "restricted");
    const execBadge = workflowExecBadge(execStatus, w.execution_label);
    return `<article class="card"><div class="task-top"><h3>${esc(w.name)}</h3><div class="toolbar-group"><span class="badge">${esc(w.id)}</span>${execBadge}</div></div><p class="muted">${esc(w.description || "")}</p><div class="pipeline">${w.steps.map((s) => `<span class="badge">${esc(s.id)} · ${esc(s.kind)}${s.bot_id ? ` · ${esc(s.bot_id)}` : ""}</span>`).join(" → ")}</div>${w.builtin ? "" : `<button class="btn btn-sm btn-danger" data-delete-workflow="${esc(w.id)}">删除</button>`}</article>`;
  }).join("")}</div>`;
  $("#btn-add-workflow").onclick = () => openWorkflowModal();
  $$('[data-delete-workflow]').forEach((el) => { el.onclick = async () => { if (!(await confirmDialog("确定删除这个工作流？", { danger: true }))) return; return withBusy(el, async () => { try { await api(`/api/workflows/${encodeURIComponent(el.dataset.deleteWorkflow)}`, { method: "DELETE" }); render(); } catch (e) { toast(e.message, "error"); } }); }; });
}

function openWorkflowModal() {
  openModal("新建工作流", `<form id="workflow-form" class="form-grid"><label>ID<input name="id" required pattern="[a-z0-9][a-z0-9_-]{0,63}"></label><label>名称<input name="name"></label><label class="full">描述<textarea name="description"></textarea></label><label class="full">步骤 JSON<textarea name="steps" required>[{"id":"implement","kind":"agent_code","bot_id":"dev"},{"id":"test","kind":"test_gate"}]</textarea></label><button class="btn btn-primary" type="submit">保存</button></form>`, (body) => {
    body.querySelector("form").onsubmit = (e) => {
      e.preventDefault();
      const submit = e.target.querySelector("[type=submit]");
      const form = Object.fromEntries(new FormData(e.target));
      return withBusy(submit, async () => {
        try {
          form.steps = JSON.parse(form.steps);
          await api("/api/workflows", { method: "POST", body: JSON.stringify(form) });
          closeModal();
          toast("工作流已保存");
          render();
        } catch (err) { toast("保存失败：" + err.message, "error"); }
      });
    };
  });
}

/* ==================== TAB 1: WORKBENCH (TASKS) ==================== */
function navigateToTab(nextTab) {
  const targetTab = (typeof KNOWN_TABS !== "undefined" && KNOWN_TABS.has(nextTab)) ? nextTab : "tasks";
  localStorage.setItem("devflow-tab", targetTab);
  const targetHash = `#/${targetTab}`;
  if (window.location.hash !== targetHash) {
    if (state.tab !== targetTab) {
      if (typeof stopBoardPoll === "function") stopBoardPoll();
      if (typeof stopLiveTicker === "function") stopLiveTicker();
    }
    state.tab = targetTab;
    setHash(targetTab);
    return;
  }
  state.tab = targetTab;
  if (state.drawerTaskId || (typeof overlayStack !== "undefined" && overlayStack.some((entry) => entry.el.id === "drawer"))) {
    closeDrawer({ syncUrl: false });
  }
  render();
}

function navigateToHistory({ status = "terminal", projectId = state.projectFilter } = {}) {
  if (typeof stopBoardPoll === "function") stopBoardPoll();
  if (typeof stopLiveTicker === "function") stopLiveTicker();
  state.historyStatus = status;
  state.historyProject = projectId || "";
  state.historyQuery = "";
  state.historyDays = "";
  state.historyDateFrom = "";
  state.historyDateTo = "";
  state.historyPage = 1;
  navigateToTab("history");
}

async function renderTasks(container) {
  const scopeKey = state.projectFilter || "*";
  const board = await api(`/api/board?limit=120${state.projectFilter ? `&project_id=${encodeURIComponent(state.projectFilter)}` : ""}`);
  state.boardScopeKey = scopeKey;
  state.projects = board.projects || [];
  mountTasksShell(container);
  await applyBoardSnapshot(board);
  if (state.drawerTaskId && !$("#drawer").classList.contains("hidden")) await refreshDrawer({ silent: true });
}

function boardStatsHtml(data) {
  const counts = data.counts || {};
  const activeCount = Number(data.active_tasks || 0);
  const queuedCount = Number(data.queued_tasks ?? counts.QUEUED ?? 0);
  const queuedPrefix = queuedCount > 0 ? `排队 ${queuedCount} · ` : "";
  const awaitingGo = Number(counts.AWAITING_GO || 0);
  const awaitingRelease = Number(counts.AWAITING_RELEASE || 0);
  const needsUser = Number(counts.NEEDS_USER || 0);
  const attention = Number(data.attention_tasks ?? (awaitingGo + awaitingRelease + needsUser));
  const doneCount = Number(counts.DONE || 0);
  const releaseFailedCount = Number(counts.RELEASE_FAILED || 0);
  const failedCount = Number(counts.FAILED || 0);
  const cancelledCount = Number(counts.CANCELLED || 0);
  const terminalTotal = Number(data.terminal_total ?? (doneCount + releaseFailedCount + failedCount + cancelledCount));
  return `<div class="overview-strip" aria-label="工作台概览">
    <div class="ov-card" data-tone="${activeCount > 0 ? "run" : "idle"}">
      <div class="ov-card-head"><span class="stat-label">运行中任务</span><span class="wb-dot" data-tone="${activeCount > 0 ? "run" : "idle"}"></span></div>
      <div class="ov-value">${activeCount}</div>
      <div class="ov-sub">${queuedPrefix}规划 ${counts.PLANNING || 0} · 开发 ${counts.DEVELOPING || 0} · 审计 ${counts.AUDITING || 0} · 发布 ${counts.RELEASING || 0}</div>
    </div>
    <div class="ov-card" data-tone="${attention > 0 ? "signal" : "idle"}">
      <div class="ov-card-head"><span class="stat-label">待人工处理</span><span class="wb-dot" data-tone="${attention > 0 ? "signal" : "idle"}"></span></div>
      <div class="ov-value">${attention}</div>
      <div class="ov-sub">待确认方案 ${awaitingGo} · 待发布 ${awaitingRelease} · 阻塞待介入 ${needsUser}</div>
    </div>
    <button type="button" class="ov-card stat-card-action" id="stat-done" data-tone="ok">
      <div class="ov-card-head"><span class="stat-label">累计结束</span><span class="badge" data-tone="ok">历史</span></div>
      <div class="ov-value">${terminalTotal}</div>
      <div class="ov-sub">已完成 ${doneCount} · 发布失败 ${releaseFailedCount} · 失败 ${failedCount} · 已取消 ${cancelledCount}</div>
    </button>
    <div class="ov-card">
      <div class="ov-card-head"><span class="stat-label">托管项目</span></div>
      <div class="ov-value">${data.project_count || 0}</div>
      <div class="ov-sub">定时任务 ${data.schedule_count || 0}</div>
    </div>
  </div>`;
}

function boardTasksHtml(activeItems, recentTerminal, terminalTotal) {
  const tierSrcMap = {
    manual_tag: "手动指定",
    manual_preset: "预设指定",
    manual_command: "手动改档",
    rule: "关键词规则",
    model: "模型分诊",
    default: "未开分诊·默认",
    fallback: "分诊失败·兜底",
    auto_escalation: "自动升档",
  };
  const tierTitle = (t) => {
    const src = t && t.tier_source ? (Object.prototype.hasOwnProperty.call(tierSrcMap, t.tier_source) ? tierSrcMap[t.tier_source] : t.tier_source) : "";
    const reason = (t && t.tier_reason) || "";
    return [src ? `来源：${src}` : "", reason].filter(Boolean).join(" · ");
  };
  const fmtTok = (value) => {
    const n = Number(value || 0);
    if (!Number.isFinite(n) || n <= 0) return "0";
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  };
  const fmtDur = (sec) => (typeof fmtDuration === "function" ? fmtDuration(sec) : (sec == null ? "—" : `${Math.round(Number(sec))}s`));
  const stgLabel = (s) => {
    if (!s) return "待开始";
    return typeof stageLabel === "function" ? stageLabel(s) : String(s);
  };
  const titleOf = (t) => (typeof taskDisplayTitle === "function" ? taskDisplayTitle(t) : String(t?.display_title || t?.title || t?.request_text || t?.id || ""));
  const issueBadgeOf = (t) => {
    const num = Number(t?.issue_number);
    if (!Number.isInteger(num) || num <= 0) return "";
    const rawUrl = typeof t?.issue_url === "string" ? t.issue_url.trim() : "";
    if (/^https?:\/\//i.test(rawUrl)) {
      return `<a href="${esc(rawUrl)}" target="_blank" rel="noopener" class="badge issue-link mono" onclick="event.stopPropagation()" title="打开 GitHub Issue #${num}">Issue #${num}</a>`;
    }
    return `<span class="badge issue-link mono">Issue #${num}</span>`;
  };
  const tokTitle = (t) => {
    const s = (t && t.token_summary) || {};
    const tot = Number(t?.total_tokens ?? s.total_tokens ?? 0);
    if (tot <= 0) return "";
    const nc = Number(t?.non_cached_tokens ?? s.non_cached_tokens ?? 0);
    const cached = Number(s.cached_input_tokens || 0);
    const out = Number(s.output_tokens || 0);
    const hit = (Number(s.cache_hit_rate || 0) * 100).toFixed(1);
    return `总 Tokens（含缓存）：${fmtTok(tot)} · 非缓存：${fmtTok(nc)} · 缓存读取：${fmtTok(cached)}（${hit}%） · 输出：${fmtTok(out)}${s.has_estimated ? " · 含历史估算" : ""}`;
  };

  const items = Array.isArray(activeItems) ? activeItems : [];
  const attentionItems = items.filter((t) => t.status === "AWAITING_GO" || t.status === "AWAITING_RELEASE" || t.status === "NEEDS_USER");
  const runningActive = items.filter((t) => ["PLANNING", "DEVELOPING", "AUDITING", "RELEASING"].includes(t.status));
  const queuedItems = items
    .filter((t) => t.status === "QUEUED")
    .sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")) || String(a.id || "").localeCompare(String(b.id || "")));
  const runningItems = [...runningActive, ...queuedItems];
  const recentItems = (Array.isArray(recentTerminal) ? recentTerminal : []).slice(0, 5);
  const totalTerm = Math.max(recentItems.length, Number(terminalTotal || 0));

  const releasePillOf = (t) => {
    const rp = t && t.release_plan && typeof t.release_plan === "object" ? t.release_plan : null;
    const rr = t && t.release_result && typeof t.release_result === "object" ? t.release_result : null;
    const recipe = (rr && rr.recipe) || (rp && rp.recipe) || "";
    if (!recipe || recipe === "legacy") return "";
    const verify = rr && rr.verify && typeof rr.verify === "object" ? rr.verify : null;
    const verifyTag = verify
      ? (verify.passed ? ` <span class="badge" data-tone="ok">核验通过</span>` : ` <span class="badge" data-tone="danger">核验失败</span>`)
      : "";
    return `<span class="badge release-pill mono" title="发布方案">${esc(recipe)}</span>${verifyTag}`;
  };

  const isDevQueuedTask = (t) => Boolean(
    t && t.status === "QUEUED" && (
      t.queue_kind === "dev"
      || String(t.paused_stage || "").toUpperCase() === "DEVELOPING"
      || Boolean(t.plan || t.plan_json || t.has_plan_md)
    )
  );

  const renderAgentCard = (t, isAttention) => {
    const title = titleOf(t);
    const devQ = isDevQueuedTask(t);
    const stageText = stgLabel(t.current_stage || (t.status === "QUEUED" ? (devQ ? "dev_queued" : "queued") : ""));
    const stepHint = t.current_step_label && t.current_step_label !== t.current_stage ? `步骤：${t.current_step_label}` : "";
    const modelText = t.current_model || (t.status === "QUEUED" ? (devQ ? "等待开发槽位" : "等待槽位") : "待分配");
    const modelHint = [t.current_cli, t.current_model, t.current_effort].filter(Boolean).join(" / ");
    const activityText = t.current_activity || (t.status === "QUEUED" ? (devQ ? "排队等待项目开发并发槽位" : "排队等待规划并发槽位") : (isAttention ? (t.last_question || "等待人工处理") : "等待执行更新"));
    const actTime = t.last_activity_at || t.updated_at;
    const elapsedText = fmtDur(t.elapsed_sec);
    const tokTotal = Number(t.total_tokens || 0);
    const needFlag = Boolean(t.needs_intervention || isAttention);
    const reasonText = t.intervention_reason || (
      t.status === "AWAITING_GO" ? "待确认方案"
        : (t.status === "AWAITING_RELEASE" ? "待确认发布" : (t.status === "NEEDS_USER" ? "需要人工介入" : ""))
    );
    return `<article class="agent-card${needFlag ? " is-attention" : ""}" data-status="${esc(t.status)}" data-task-id="${esc(t.id)}" tabindex="0" role="button" aria-label="打开任务 ${esc(title)}">
      <div class="agent-card-head">
        <div class="agent-title-wrap">
          <div class="agent-title">${esc(title)}</div>
          <div class="agent-id-row">
            <span class="mono">${esc(t.id)}</span>
            ${t.tier ? `<span class="badge tier-badge" data-tier="${esc(t.tier)}" title="${esc(tierTitle(t))}">${esc(t.tier)}</span>` : ""}
            <span class="badge">${esc(t.project_id || "未识别")}</span>
            ${releasePillOf(t)}
            ${issueBadgeOf(t)}
            ${t.holds_dev_slot ? `<span class="badge badge-warn" title="暂停中仍占用项目开发并发槽位，回复继续或 cancel 可释放">占开发槽</span>` : ""}
            ${t.rework_count ? `<span class="muted">返工 ${Number(t.rework_count)}</span>` : ""}
            ${t.conflict_rework_count ? `<span class="muted">冲突返工 ${Number(t.conflict_rework_count)}</span>` : ""}
          </div>
        </div>
        <div class="agent-badges">${statusBadge(t.status)}</div>
      </div>
      ${needFlag && reasonText ? `<div class="agent-reason" data-intervention-reason="${esc(reasonText)}">需人工介入 · ${esc(reasonText)}</div>` : ""}
      <div class="agent-meta-grid">
        <div class="agent-meta-item" title="${esc(stepHint)}">
          <span class="agent-meta-label">阶段</span>
          <span class="agent-meta-val">${esc(stageText)}</span>
        </div>
        <div class="agent-meta-item" title="${esc(modelHint)}">
          <span class="agent-meta-label">模型</span>
          <span class="agent-meta-val mono">${esc(modelText)}</span>
        </div>
      </div>
      <div class="agent-activity">
        <span class="agent-activity-text" title="${esc(activityText)}">${esc(activityText)}</span>
        <span class="agent-activity-time mono">${esc(fmtTime(actTime))}</span>
      </div>
      <div class="agent-foot">
        <div class="agent-metrics">
          <span title="累计执行耗时">耗时 <strong class="mono" data-live-started="${esc(t.live_started_at || "")}" data-base-elapsed="${Number(t.base_elapsed_sec || 0)}">${esc(elapsedText)}</strong></span>
          <span title="${esc(tokTitle(t))}">Tokens <strong class="mono">${tokTotal > 0 ? esc(fmtTok(tokTotal)) : "—"}</strong></span>
          ${t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noopener" class="mono" onclick="event.stopPropagation()">PR #${Number(t.pr_number)}</a>` : ""}
        </div>
        <div class="agent-actions">
          ${t.status === "AWAITING_RELEASE" ? `<button type="button" class="btn btn-sm btn-ok" data-release-task="${esc(t.id)}" data-release-label="执行发布">执行发布</button>` : ""}
          <button type="button" class="btn btn-sm" data-open-task="${esc(t.id)}" data-open-sub="plan">详情</button>
          <button type="button" class="btn btn-sm" data-open-task="${esc(t.id)}" data-open-sub="logs">日志</button>
        </div>
      </div>
    </article>`;
  };

  const renderRecentRow = (t) => {
    const title = titleOf(t);
    const tone = t.status === "DONE" ? "ok" : ((t.status === "FAILED" || t.status === "RELEASE_FAILED") ? "danger" : "idle");
    const tokTotal = Number(t.total_tokens || 0);
    const doneTime = t.finished_at || t.updated_at;
    return `<div class="recent-row" data-status="${esc(t.status)}" data-task-id="${esc(t.id)}" tabindex="0" role="button" aria-label="打开任务 ${esc(title)}">
      <div class="recent-main">
        <span class="wb-dot" data-tone="${tone}" aria-hidden="true"></span>
        <div class="recent-title-col">
          <div class="recent-title">${esc(title)}</div>
          <div class="recent-sub">
            <span class="mono">${esc(t.id)}</span>
            ${t.tier ? `<span class="badge tier-badge" data-tier="${esc(t.tier)}" title="${esc(tierTitle(t))}">${esc(t.tier)}</span>` : ""}
            <span>${esc(t.project_id || "未识别")}</span>
            ${releasePillOf(t)}
            ${issueBadgeOf(t)}
            ${t.current_model ? `<span class="mono">${esc(t.current_model)}</span>` : ""}
          </div>
        </div>
      </div>
      <div class="recent-meta">
        ${statusBadge(t.status)}
        <span class="mono small" title="累计耗时">${esc(fmtDur(t.elapsed_sec))}</span>
        <span class="mono small" title="${esc(tokTitle(t))}">${tokTotal > 0 ? `${esc(fmtTok(tokTotal))} tok` : "—"}</span>
        ${t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noopener" class="mono small" onclick="event.stopPropagation()">#${Number(t.pr_number)}</a>` : ""}
        <span class="muted small mono">${esc(fmtTime(doneTime))}</span>
        <span class="recent-actions">
          ${t.status === "RELEASE_FAILED" ? `<button type="button" class="btn btn-sm btn-ok" data-release-task="${esc(t.id)}" data-release-label="重试发布">重试发布</button>` : ""}
          ${t.can_resync_issue ? `<button type="button" class="btn btn-sm btn-primary" data-resync-task="${esc(t.id)}" data-resync-issue="${Number(t.issue_number || 0)}" title="拉取最新 Issue #${Number(t.issue_number || 0)} 并重新建单">重新同步</button>` : ""}
          <button type="button" class="btn btn-sm btn-ghost" data-open-task="${esc(t.id)}" data-open-sub="plan">详情</button>
          <button type="button" class="btn btn-sm btn-ghost" data-open-task="${esc(t.id)}" data-open-sub="logs">日志</button>
        </span>
      </div>
    </div>`;
  };

  return `<div class="wb-sections">
    <section class="wb-section" id="section-attention" aria-label="待你处理">
      <div class="wb-section-head">
        <div class="wb-section-title">
          <span class="wb-dot" data-tone="${attentionItems.length ? "signal" : "idle"}"></span>
          <span>待你处理</span>
          <span class="badge" data-tone="${attentionItems.length ? "signal" : "idle"}">${attentionItems.length}</span>
        </div>
        <span class="muted small">方案待确认与执行阻塞优先置顶</span>
      </div>
      ${attentionItems.length ? `<div class="agent-grid">${attentionItems.map((t) => renderAgentCard(t, true)).join("")}</div>` : `<div class="section-empty"><span>当前无待处理任务</span><span class="muted small">所有方案审批与人工介入项已清零</span></div>`}
    </section>

    <section class="wb-section" id="section-running" aria-label="正在进行">
      <div class="wb-section-head">
        <div class="wb-section-title">
          <span class="wb-dot" data-tone="${runningItems.length ? "run" : "idle"}"></span>
          <span>正在进行</span>
          <span class="badge" data-tone="${runningItems.length ? "run" : "idle"}">${runningItems.length}</span>
        </div>
        <span class="muted small">规划 · 开发 · 审计 · 发布实时运行态</span>
      </div>
      ${runningItems.length ? `<div class="agent-grid">${runningItems.map((t) => renderAgentCard(t, false)).join("")}</div>` : `<div class="section-empty"><span>当前无正在运行的 Agent 任务</span><span class="muted small">点击上方「+ 新建任务」发起研发流程</span></div>`}
    </section>

    <section class="wb-section" id="section-recent" aria-label="最近结束">
      <div class="wb-section-head">
        <div class="wb-section-title">
          <span class="wb-dot" data-tone="ok"></span>
          <span>最近结束</span>
          <span class="badge">${recentItems.length} / ${totalTerm}</span>
        </div>
        <button type="button" class="btn btn-sm btn-ghost" id="btn-view-all-history">查看全部历史</button>
      </div>
      ${recentItems.length ? `<div class="recent-list">${recentItems.map(renderRecentRow).join("")}</div>` : `<div class="section-empty"><span>暂无最近结束的任务</span><span class="muted small">终态任务将自动归档至任务历史</span></div>`}
    </section>
  </div>`;
}

function bindTaskCards() {
  $$(`[data-release-task]`).forEach((btn) => {
    btn.onclick = async (event) => {
      event.stopPropagation();
      const tid = btn.dataset.releaseTask;
      const lbl = btn.dataset.releaseLabel || "执行发布";
      if (await confirmDialog(`确定为任务 ${tid} ${lbl}？`)) {
        withBusy(btn, () => sendTaskAction(tid, "release", "release"));
      }
    };
  });
  $$(`[data-resync-task]`).forEach((btn) => {
    btn.onclick = (event) => {
      event.stopPropagation();
      const tid = btn.dataset.resyncTask;
      const issueNum = Number(btn.dataset.resyncIssue || 0);
      withBusy(btn, () => resyncTaskIssue(tid, issueNum));
    };
  });
  $$(`[data-open-task]`).forEach((btn) => {
    btn.onclick = (event) => {
      event.stopPropagation();
      openTaskDrawer(btn.dataset.openTask, btn.dataset.openSub || "plan");
    };
  });
  $$(`[data-task-id]`).forEach((el) => {
    el.onclick = () => openTaskDrawer(el.dataset.taskId, "plan");
    el.onkeydown = (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      openTaskDrawer(el.dataset.taskId, "plan");
    };
  });
}

function updateBoardProjectOptions(projects) {
  const select = $("#filter-project");
  if (!select || document.activeElement === select) return;
  const signature = projects.map((p) => `${p.id}:${p.label}`).join("|");
  if (select.dataset.signature === signature) return;
  select.dataset.signature = signature;
  select.innerHTML = [`<option value="">全部项目</option>`, ...projects.map((p) => `<option value="${esc(p.id)}">${esc(p.label)} (${esc(p.id)})</option>`)].join("");
  select.value = state.projectFilter;
}

function mountTasksShell(container) {
  if ($("#tasks-body") && $("#tasks-toolbar")) return;
  container.innerHTML = `<div id="tasks-toolbar" class="toolbar"><div class="toolbar-group"><button id="btn-new-task" class="btn btn-primary">+ 新建任务</button><select id="filter-project" style="width:auto" aria-label="按项目筛选"></select></div><div class="toolbar-group"><button id="btn-go-history" class="btn btn-sm">任务历史</button></div></div><div id="tasks-stats"></div><div id="tasks-body"></div>`;
  $("#filter-project").onchange = (e) => { state.projectFilter = e.target.value; state.boardVersion = ""; state.boardScopeKey = e.target.value || "*"; render(); };
  $("#filter-project").onblur = () => updateBoardProjectOptions(state.projects || []);
  $("#btn-new-task").onclick = () => openNewTaskModal();
  $("#btn-go-history").onclick = () => navigateToHistory({ status: "terminal", projectId: state.projectFilter });
}

async function applyBoardSnapshot(data) {
  if (!data || data.unchanged) return;
  const request = ++state.taskRequest;
  if (request !== state.taskRequest || state.tab !== "tasks") return;
  const stats = $("#tasks-stats");
  const body = $("#tasks-body");
  if (!stats || !body) return;
  state.lastBoard = data;
  state.activeTaskCount = data.active_tasks || 0;
  state.queuedTaskCount = Number(data.queued_tasks ?? data.counts?.QUEUED ?? 0);
  state.boardVersion = data.version || state.boardVersion;
  state.projects = data.projects || state.projects;
  const fallbackTasks = Array.isArray(data.tasks) ? data.tasks : [];
  const activeItems = Array.isArray(data.active_items)
    ? data.active_items
    : fallbackTasks.filter((t) => !["DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"].includes(t.status));
  const recentTerminal = Array.isArray(data.recent_terminal)
    ? data.recent_terminal.slice(0, 5)
    : fallbackTasks.filter((t) => ["DONE", "FAILED", "CANCELLED", "RELEASE_FAILED"].includes(t.status)).slice(0, 5);
  const terminalTotal = Number(
    data.terminal_total ?? (
      Number(data.counts?.DONE || 0) + Number(data.counts?.FAILED || 0) + Number(data.counts?.CANCELLED || 0) + Number(data.counts?.RELEASE_FAILED || 0)
    )
  );
  const focusedTaskId = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.taskId : "";
  const mainScroll = $("#content")?.scrollTop || 0;
  stats.innerHTML = boardStatsHtml(data);
  body.innerHTML = boardTasksHtml(activeItems, recentTerminal, terminalTotal);
  const statDone = $("#stat-done");
  if (statDone) statDone.onclick = () => navigateToHistory({ status: "terminal", projectId: state.projectFilter });
  const viewAllBtn = $("#btn-view-all-history");
  if (viewAllBtn) viewAllBtn.onclick = () => navigateToHistory({ status: "terminal", projectId: state.projectFilter });
  updateBoardProjectOptions(data.projects || []);
  bindTaskCards();
  if (typeof syncLiveTicker === "function") syncLiveTicker();
  if ($("#content")) $("#content").scrollTop = mainScroll;
  if (focusedTaskId) { const next = $$(`[data-task-id]`).find((el) => el.dataset.taskId === focusedTaskId); if (next) next.focus(); }
}

/* ==================== TAB 1B: TASK HISTORY ==================== */
async function renderHistory(container) {
  const request = ++state.historyRequest;
  if (!state.projects || !state.projects.length) {
    try {
      const projs = await api("/api/projects");
      if (Array.isArray(projs)) state.projects = projs.map((p) => ({ id: p.id, label: p.label }));
    } catch {
      // Keep existing project list if /api/projects is unavailable
    }
  }
  const dateBounds = typeof localDateBoundsToUtc === "function"
    ? localDateBoundsToUtc(state.historyDateFrom, state.historyDateTo)
    : { tsFrom: undefined, tsTo: undefined };
  const fetchHistoryPage = (pageNum) => api(buildTaskListUrl({
    limit: state.historyPageSize,
    offset: (pageNum - 1) * state.historyPageSize,
    paged: 1,
    scope: "terminal",
    status: ["DONE", "FAILED", "RELEASE_FAILED", "CANCELLED"].includes(state.historyStatus) ? state.historyStatus : undefined,
    projectId: state.historyProject || undefined,
    q: state.historyQuery || undefined,
    days: state.historyDays || undefined,
    tsFrom: dateBounds.tsFrom,
    tsTo: dateBounds.tsTo,
    sort: "finished_at",
    order: state.historyOrder || "desc",
  }));

  let page = await fetchHistoryPage(state.historyPage);
  if (request !== state.historyRequest || state.tab !== "history") return;
  const total = Number(page.total || 0);
  const totalPages = Math.max(1, Math.ceil(total / state.historyPageSize));
  if (total && (!page.items || !page.items.length) && state.historyPage > totalPages) {
    state.historyPage = totalPages;
    page = await fetchHistoryPage(totalPages);
    if (request !== state.historyRequest || state.tab !== "history") return;
  }

  const items = Array.isArray(page.items) ? page.items : [];
  const tierSrcMap = {
    manual_tag: "手动指定",
    manual_preset: "预设指定",
    manual_command: "手动改档",
    rule: "关键词规则",
    model: "模型分诊",
    default: "未开分诊·默认",
    fallback: "分诊失败·兜底",
    auto_escalation: "自动升档",
  };
  const histTierTitle = (t) => {
    const src = t && t.tier_source ? (Object.prototype.hasOwnProperty.call(tierSrcMap, t.tier_source) ? tierSrcMap[t.tier_source] : t.tier_source) : "";
    const reason = (t && t.tier_reason) || "";
    return [src ? `来源：${src}` : "", reason].filter(Boolean).join(" · ");
  };
  const fmtTok = (value) => (typeof fmtTokens === "function" ? fmtTokens(value) : String(value || 0));
  const fmtDur = (sec) => (typeof fmtDuration === "function" ? fmtDuration(sec) : (sec == null ? "—" : `${Math.round(Number(sec))}s`));
  const stgLabel = (s) => (s ? (typeof stageLabel === "function" ? stageLabel(s) : String(s)) : "—");
  const titleOf = (t) => (typeof taskDisplayTitle === "function" ? taskDisplayTitle(t) : String(t?.display_title || t?.title || t?.request_text || t?.id || ""));
  const histIssueBadge = (t) => {
    const num = Number(t?.issue_number);
    if (!Number.isInteger(num) || num <= 0) return "";
    const rawUrl = typeof t?.issue_url === "string" ? t.issue_url.trim() : "";
    if (/^https?:\/\//i.test(rawUrl)) {
      return `<a href="${esc(rawUrl)}" target="_blank" rel="noopener" class="badge issue-link mono" onclick="event.stopPropagation()" title="打开 GitHub Issue #${num}">Issue #${num}</a>`;
    }
    return `<span class="badge issue-link mono">Issue #${num}</span>`;
  };
  const histTokTitle = (t) => {
    const s = (t && t.token_summary) || {};
    const tot = Number(t?.total_tokens ?? s.total_tokens ?? 0);
    if (tot <= 0) return "";
    const nc = Number(t?.non_cached_tokens ?? s.non_cached_tokens ?? 0);
    const cached = Number(s.cached_input_tokens || 0);
    const hit = (Number(s.cache_hit_rate || 0) * 100).toFixed(1);
    return `总 Tokens：${fmtTok(tot)} · 非缓存：${fmtTok(nc)} · 缓存读取：${fmtTok(cached)}（${hit}%）`;
  };

  const statusTabs = [
    ["terminal", "全部终态"],
    ["DONE", "已完成"],
    ["RELEASE_FAILED", "发布失败"],
    ["FAILED", "失败"],
    ["CANCELLED", "已取消"],
  ];
  const daysOpts = [
    ["", "全部时间"],
    ["1", "近 24h"],
    ["7", "近 7 天"],
    ["30", "近 30 天"],
    ["90", "近 90 天"],
  ];
  const projOpts = [
    `<option value="">全部项目</option>`,
    ...(state.projects || []).map((p) => `<option value="${esc(p.id)}" ${state.historyProject === p.id ? "selected" : ""}>${esc(p.label)} (${esc(p.id)})</option>`),
  ].join("");
  const sortLabel = state.historyOrder === "asc" ? "升序" : "降序";

  container.innerHTML = `
    <div class="history-toolbar">
      <div class="history-filters-row">
        <div class="status-filters" role="group" aria-label="终态筛选">
          ${statusTabs.map(([val, label]) => `<button type="button" class="btn btn-sm ${state.historyStatus === val ? "btn-primary" : ""}" data-history-status="${val}">${label}</button>`).join("")}
        </div>
        <div class="toolbar-group">
          <select id="history-project" aria-label="按项目筛选">${projOpts}</select>
          <select id="history-days" aria-label="按时间范围筛选">
            ${daysOpts.map(([val, label]) => `<option value="${val}" ${state.historyDays === val ? "selected" : ""}>${label}</option>`).join("")}
          </select>
          <button type="button" class="btn btn-sm" id="history-sort-toggle" aria-label="切换完成时间排序">完成时间：${sortLabel}</button>
        </div>
      </div>
      <div class="history-filters-row">
        <div class="history-date-group">
          <span class="muted small">日期范围</span>
          <input type="date" id="history-date-from" value="${esc(state.historyDateFrom)}" aria-label="起始日期">
          <span class="muted small">至</span>
          <input type="date" id="history-date-to" value="${esc(state.historyDateTo)}" aria-label="结束日期">
        </div>
        <div class="search-group">
          <input id="history-search" value="${esc(state.historyQuery)}" placeholder="搜索任务名称或任务编号…" aria-label="搜索任务名称或编号">
          <button type="button" class="btn btn-sm" id="history-search-btn">搜索</button>
          <button type="button" class="btn btn-sm btn-ghost" id="history-clear-btn">重置</button>
        </div>
      </div>
    </div>

    ${items.length ? `<div class="table-wrap">
      <table class="history-table">
        <thead>
          <tr>
            <th>任务名称 / 编号</th>
            <th>终态</th>
            <th>项目</th>
            <th>阶段 / 模型</th>
            <th>耗时</th>
            <th>Tokens</th>
            <th>PR</th>
            <th><button type="button" class="history-sort-btn" id="history-col-sort">完成时间 (${sortLabel})</button></th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          ${items.map((t) => {
            const title = titleOf(t);
            const tokTotal = Number(t.total_tokens || 0);
            const doneTime = t.finished_at || t.updated_at;
            return `<tr class="clickable" data-history-task-id="${esc(t.id)}" tabindex="0" role="button" aria-label="查看历史任务 ${esc(title)}">
              <td class="history-title-cell">
                <div class="history-task-title">${esc(title)}</div>
                <div class="history-task-id">
                  <span class="mono">${esc(t.id)}</span>
                  ${t.tier ? `<span class="badge tier-badge" data-tier="${esc(t.tier)}" title="${esc(histTierTitle(t))}">${esc(t.tier)}</span>` : ""}
                  ${histIssueBadge(t)}
                </div>
              </td>
              <td>${statusBadge(t.status)}${(() => {
                const parts = [];
                const recipe = (t.release_result && t.release_result.recipe) || (t.release_plan && t.release_plan.recipe) || "";
                if (recipe && recipe !== "legacy") parts.push(`方案: ${recipe}`);
                const verify = t.release_result && t.release_result.verify;
                if (verify && typeof verify === "object") parts.push(verify.passed ? "核验通过" : "核验失败");
                if (t.status !== "DONE" && t.error_message) parts.push(String(t.error_message).slice(0, 32));
                return parts.length ? `<span class="tok-sub" title="${esc(t.error_message || parts.join(" · "))}">${esc(parts.join(" · "))}</span>` : "";
              })()}</td>
              <td>${esc(t.project_id || "—")}</td>
              <td><div>${esc(stgLabel(t.current_stage))}</div><span class="tok-sub mono">${esc(t.current_model || "—")}</span></td>
              <td class="mono small">${esc(fmtDur(t.elapsed_sec))}</td>
              <td>${tokTotal > 0 ? `<button type="button" class="tok-link-btn mono small" data-open-task="${esc(t.id)}" data-open-sub="tokens" title="${esc(histTokTitle(t))}">${esc(fmtTok(tokTotal))}<span class="tok-sub">非缓存 ${esc(fmtTok(t.non_cached_tokens || 0))}</span></button>` : `<span class="muted">—</span>`}</td>
              <td>${t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noopener" class="mono small" onclick="event.stopPropagation()">#${Number(t.pr_number)}</a>` : `<span class="muted">—</span>`}</td>
              <td class="muted small mono">${esc(fmtTime(doneTime))}</td>
              <td>
                <div class="agent-actions">
                  ${t.status === "RELEASE_FAILED" ? `<button type="button" class="btn btn-sm btn-ok" data-release-task="${esc(t.id)}" data-release-label="重试发布">重试发布</button>` : ""}
                  ${t.can_resync_issue ? `<button type="button" class="btn btn-sm btn-primary" data-resync-task="${esc(t.id)}" data-resync-issue="${Number(t.issue_number || 0)}" title="拉取最新 Issue #${Number(t.issue_number || 0)} 并重新建单">重新同步</button>` : ""}
                  <button type="button" class="btn btn-sm btn-ghost" data-open-task="${esc(t.id)}" data-open-sub="plan">详情</button>
                  <button type="button" class="btn btn-sm btn-ghost" data-open-task="${esc(t.id)}" data-open-sub="logs">日志</button>
                </div>
              </td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    </div>
    <div class="pagination">
      <button type="button" class="btn btn-sm" id="history-prev" ${state.historyPage <= 1 ? "disabled" : ""}>上一页</button>
      <span>第 ${state.historyPage} 页，共 ${totalPages} 页 · 共 ${total} 条</span>
      <button type="button" class="btn btn-sm" id="history-next" ${state.historyPage >= totalPages ? "disabled" : ""}>下一页</button>
    </div>` : `<div class="card empty-state">当前筛选条件下暂无历史任务</div>`}
  `;

  $$("[data-history-status]").forEach((btn) => {
    btn.onclick = () => {
      state.historyStatus = btn.dataset.historyStatus;
      state.historyPage = 1;
      render();
    };
  });
  const projSel = $("#history-project");
  if (projSel) projSel.onchange = (e) => { state.historyProject = e.target.value; state.historyPage = 1; render(); };
  const daysSel = $("#history-days");
  if (daysSel) daysSel.onchange = (e) => {
    state.historyDays = e.target.value;
    if (state.historyDays) { state.historyDateFrom = ""; state.historyDateTo = ""; }
    state.historyPage = 1;
    render();
  };
  const dateFromEl = $("#history-date-from");
  if (dateFromEl) dateFromEl.onchange = (e) => {
    state.historyDateFrom = e.target.value;
    if (state.historyDateFrom) state.historyDays = "";
    state.historyPage = 1;
    render();
  };
  const dateToEl = $("#history-date-to");
  if (dateToEl) dateToEl.onchange = (e) => {
    state.historyDateTo = e.target.value;
    if (state.historyDateTo) state.historyDays = "";
    state.historyPage = 1;
    render();
  };
  const runSearch = () => {
    const input = $("#history-search");
    state.historyQuery = input ? input.value.trim() : "";
    state.historyPage = 1;
    render();
  };
  const searchInput = $("#history-search");
  if (searchInput) searchInput.onkeydown = (e) => { if (e.key === "Enter") runSearch(); };
  const searchBtn = $("#history-search-btn");
  if (searchBtn) searchBtn.onclick = runSearch;
  const clearBtn = $("#history-clear-btn");
  if (clearBtn) clearBtn.onclick = () => {
    state.historyStatus = "terminal";
    state.historyProject = "";
    state.historyDays = "";
    state.historyDateFrom = "";
    state.historyDateTo = "";
    state.historyQuery = "";
    state.historyOrder = "desc";
    state.historyPage = 1;
    render();
  };
  const toggleSort = () => {
    state.historyOrder = state.historyOrder === "asc" ? "desc" : "asc";
    state.historyPage = 1;
    render();
  };
  const sortBtn = $("#history-sort-toggle");
  if (sortBtn) sortBtn.onclick = toggleSort;
  const colSortBtn = $("#history-col-sort");
  if (colSortBtn) colSortBtn.onclick = toggleSort;
  const prevBtn = $("#history-prev");
  if (prevBtn) prevBtn.onclick = () => { if (state.historyPage > 1) { state.historyPage -= 1; render(); } };
  const nextBtn = $("#history-next");
  if (nextBtn) nextBtn.onclick = () => { if (state.historyPage < totalPages) { state.historyPage += 1; render(); } };

  $$("[data-release-task]").forEach((btn) => {
    btn.onclick = async (event) => {
      event.stopPropagation();
      const tid = btn.dataset.releaseTask;
      const lbl = btn.dataset.releaseLabel || "重试发布";
      if (await confirmDialog(`确定为任务 ${tid} ${lbl}？`)) {
        withBusy(btn, () => sendTaskAction(tid, "release", "release"));
      }
    };
  });
  $$("[data-resync-task]").forEach((btn) => {
    btn.onclick = (event) => {
      event.stopPropagation();
      const tid = btn.dataset.resyncTask;
      const issueNum = Number(btn.dataset.resyncIssue || 0);
      withBusy(btn, () => resyncTaskIssue(tid, issueNum));
    };
  });
  $$("[data-open-task]").forEach((btn) => {
    btn.onclick = (event) => {
      event.stopPropagation();
      openTaskDrawer(btn.dataset.openTask, btn.dataset.openSub || "plan", { syncHash: false });
    };
  });
  $$("[data-history-task-id]").forEach((row) => {
    const openRow = () => openTaskDrawer(row.dataset.historyTaskId, "plan", { syncHash: false });
    row.onclick = openRow;
    row.onkeydown = (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      openRow();
    };
  });
}

function openNewTaskModal() {
  const projOpts = [
    `<option value="">自动识别项目</option>`,
    ...state.projects.map((p) => `<option value="${esc(p.id)}">${esc(p.label)} (${esc(p.id)})</option>`),
  ].join("");
  openModal("新建研发任务", `
    <form id="new-task-form">
      <div class="field-row">
        <div class="field"><label>目标项目</label><select name="project_id">${projOpts}</select></div>
        <div class="field"><label>思考档位</label><select name="preset"><option value="">默认</option><option value="fast">#fast（轻量）</option><option value="heavy">#heavy（深度）</option></select></div>
      </div>
      <div class="field"><label>需求描述</label><textarea name="request_text" rows="5" placeholder="清楚描述你想改的功能或修的 Bug…" required></textarea></div>
      <div class="field"><label>发布方式（可选）</label><textarea name="release_text" rows="2" placeholder="例如：使用 github_release 打 v1.9.0，或「这次不发了」；留空则按项目默认方案"></textarea></div>
      <div class="toolbar-group" style="justify-content:flex-end">
        <button type="button" class="btn" id="cancel-new-task">取消</button>
        <button type="submit" class="btn btn-primary">提交给 Supervisor</button>
      </div>
    </form>
  `, (root) => {
    root.querySelector("#cancel-new-task").onclick = closeModal;
    root.querySelector("#new-task-form").onsubmit = async (e) => {
      e.preventDefault();
      const submit = e.target.querySelector("[type=submit]");
      const fd = new FormData(e.target);
      return withBusy(submit, async () => {
        try {
          await api("/api/tasks", {
            method: "POST",
            body: JSON.stringify({
              project_id: fd.get("project_id") || null,
              preset: fd.get("preset") || "",
              request_text: fd.get("request_text"),
              release_text: fd.get("release_text") || "",
            }),
          });
          closeModal();
          toast("已提交任务，Supervisor 正在生成方案…");
          setTimeout(() => state.tab === "tasks" ? refreshTasksBoard(true) : render(), 600);
        } catch (err) {
          toast("提交失败：" + err.message, "error");
        }
      });
    };
  });
}

async function openTaskDrawer(taskId, sub = "plan", { syncHash = true } = {}) {
  if (!/^[A-Za-z0-9_.-]+$/.test(taskId)) return;
  const subAllowed = typeof KNOWN_DRAWER_SUBS !== "undefined"
    ? KNOWN_DRAWER_SUBS.has(sub)
    : ["plan", "logs", "diff", "events", "tokens"].includes(sub);
  const nextSub = subAllowed ? sub : "plan";
  const alreadyOpen = state.drawerTaskId === taskId
    && state.drawerSub === nextSub
    && !$("#drawer").classList.contains("hidden");
  if (alreadyOpen) return;
  stopSSE();
  if ($("#drawer-actions").dataset.taskId !== taskId) {
    delete $("#drawer-actions").dataset.taskId;
    delete $("#drawer-actions").dataset.signature;
    $("#drawer-actions").innerHTML = "";
    $("#drawer-title").textContent = taskId;
    $("#drawer-meta").textContent = "";
    $("#drawer-body").textContent = "";
    $$("#drawer-tabs button").forEach(button => { button.onclick = null; });
  }
  state.drawerTaskId = taskId;
  state.drawerSub = nextSub;
  state.selectedLogFile = "";
  openOverlay($("#drawer"));
  $("#drawer-backdrop").classList.remove("hidden");
  if (syncHash && state.tab === "tasks") {
    const targetHash = "#/" + "tasks/" + encodeURIComponent(taskId) + "/" + state.drawerSub;
    if (window.location.hash !== targetHash) setHash(`tasks/${encodeURIComponent(taskId)}/${state.drawerSub}`);
  }
  try {
    await refreshDrawer();
  } catch (err) {
    closeDrawer({ syncUrl: true });
    if (err.status === 404) {
      toast("任务不存在或已被清理", "error");
      return;
    }
    throw err;
  }
}

function drawerTaskSignature(task) {
  const allowedStages = Array.isArray(task.allowed_resume_stages) ? task.allowed_resume_stages.join(",") : "";
  const auditSig = task.audit_review ? `${task.audit_review.status || ""}:${task.audit_review.round || ""}:${task.audit_review.overridden_by_tests ? 1 : 0}` : "";
  const relRevSig = task.release_review ? `${task.release_review.status || ""}:${task.release_review.round || ""}` : "";
  const lastRevSig = task.last_review ? `${task.last_review.source || ""}:${task.last_review.status || ""}:${task.last_review.round || ""}` : "";
  const testRuns = Array.isArray(task.test_runs) ? task.test_runs : [];
  const testSig = `${testRuns.length}:${testRuns.length ? (testRuns[testRuns.length - 1].at || "") : ""}`;
  return [
    task.status, task.paused_stage, task.queue_kind, task.holds_dev_slot, task.display_title, task.title,
    task.updated_at, task.finished_at, task.rework_count, task.conflict_rework_count, task.pr_number,
    task.pr_url, task.head_sha, task.has_plan_md, task.latest_log_file, task.last_question, task.error_message,
    task.latest_event_id, task.tier, task.tier_reason, task.tier_source, task.total_tokens,
    task.non_cached_tokens, task.token_usage?.totals?.calls, task.current_stage, task.current_model,
    task.current_activity, task.merged_sha, task.release_status, allowedStages, auditSig, relRevSig, lastRevSig, testSig,
  ].map((v) => String(v ?? "")).join("|");
}

function syncLogFileOptions(task) {
  const select = $("#log-file-sel");
  if (!select) return;
  const selected = state.selectedLogFile;
  const files = (task.log_files || []).slice().reverse();
  select.innerHTML = [`<option value="">自动追踪最新日志</option>`, ...files.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`)].join("");
  select.value = files.includes(selected) ? selected : "";
}

async function refreshDrawer({ silent = false } = {}) {
  if (!state.drawerTaskId) return;
  if (!silent) stopSSE();
  const taskId = state.drawerTaskId;
  const request = ++state.drawerRequest;
  // Opening a drawer invalidates older requests immediately. A poll only
  // supersedes an in-flight load once it has detail available to render.
  if (!silent) {
    state.drawerRenderRequest = request;
    state.drawerPendingPolls = new Set();
    // The first successful response must render the selected tab for this opening.
    state.drawerSignature = null;
  }
  const polls = state.drawerPendingPolls;
  const current = () => request >= state.drawerRenderRequest && taskId === state.drawerTaskId;
  const detail = api(`/api/tasks/${encodeURIComponent(taskId)}`);
  if (silent) polls.add(detail);
  let task;
  try {
    task = await detail;
  } catch (err) {
    // A concurrent poll for this opening can still initialize the drawer.
    while (!silent && current() && polls.size) {
      try {
        await Promise.any(polls);
      } catch {
        // Check for additional polls started while these requests settled.
      }
    }
    if (current()) throw err;
    return;
  } finally {
    if (silent) polls.delete(detail);
  }
  if (!current()) return;
  state.drawerRenderRequest = request;
  const signature = drawerTaskSignature(task);
  const latestEventId = Number(task.latest_event_id ?? task.events?.at(-1)?.id ?? 0);
  const changed = $("#drawer-actions").dataset.taskId !== taskId || signature !== state.drawerSignature || latestEventId !== state.drawerEventId;
  // A poll can supersede the initial detail request before the log terminal or its stream is ready.
  if (state.drawerSub === "logs" && task.status !== "QUEUED") {
    const termSet = typeof TERMINAL_STATES !== "undefined"
      ? TERMINAL_STATES
      : new Set(["DONE", "FAILED", "RELEASE_FAILED", "CANCELLED"]);
    const files = Array.isArray(task.log_files) ? task.log_files : [];
    const latestFile = task.latest_log_file || (files.length ? files[files.length - 1] : "");
    const staticLogs = termSet.has(task.status) || Boolean(state.selectedLogFile && latestFile && state.selectedLogFile !== latestFile);
    if (!$("#log-terminal") || (!staticLogs && !state.sse)) silent = false;
  }
  if (silent && !changed) return;
  state.drawerSignature = signature;
  state.drawerEventId = latestEventId;
  const drawerTierSrcMap = {
    manual_tag: "手动指定",
    manual_preset: "预设指定",
    manual_command: "手动改档",
    rule: "关键词规则",
    model: "模型分诊",
    default: "未开分诊·默认",
    fallback: "分诊失败·兜底",
    auto_escalation: "自动升档",
  };
  const drawerTierSrc = task.tier_source ? (Object.prototype.hasOwnProperty.call(drawerTierSrcMap, task.tier_source) ? drawerTierSrcMap[task.tier_source] : task.tier_source) : "";
  const drawerTierTitle = [drawerTierSrc ? `来源：${drawerTierSrc}` : "", task.tier_reason || ""].filter(Boolean).join(" · ");
  const fmtDrawerTok = (value) => {
    const n = Number(value || 0);
    if (!Number.isFinite(n) || n <= 0) return "0";
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  };
  const tokTot = Number(task.token_usage?.totals?.total_tokens ?? task.total_tokens ?? 0);
  const tokNc = Number(task.token_usage?.totals?.non_cached_tokens ?? task.non_cached_tokens ?? 0);
  const tokHit = (Number(task.token_usage?.totals?.cache_hit_rate ?? task.token_summary?.cache_hit_rate ?? 0) * 100).toFixed(1);
  const tokEst = Boolean(task.token_usage?.has_estimated ?? task.token_summary?.has_estimated);
  const tokMetaHtml = tokTot > 0
    ? ` · <span class="mono" title="总吞吐含缓存读取，非缓存=新输入+缓存写入+输出">Tokens：总 ${esc(fmtDrawerTok(tokTot))} / 非缓存 ${esc(fmtDrawerTok(tokNc))}（缓存 ${esc(tokHit)}%）${tokEst ? " · 含估算" : ""}</span>`
    : "";
  const drawerHeading = String(task.display_title || task.title || task.plan?.title || task.id || "");
  const drawerStageText = task.current_stage ? (typeof stageLabel === "function" ? stageLabel(task.current_stage) : String(task.current_stage)) : "";
  const drawerStageModel = [drawerStageText, task.current_model || ""].filter(Boolean).join(" · ");
  const drawerIssueNum = Number(task.issue_number);
  const drawerIssueUrl = typeof task.issue_url === "string" ? task.issue_url.trim() : "";
  const drawerIssueHtml = Number.isInteger(drawerIssueNum) && drawerIssueNum > 0
    ? (/^https?:\/\//i.test(drawerIssueUrl)
      ? ` · <a href="${esc(drawerIssueUrl)}" target="_blank" rel="noopener" class="badge issue-link mono">Issue #${drawerIssueNum}</a>`
      : ` · <span class="badge issue-link mono">Issue #${drawerIssueNum}</span>`)
    : "";
  const projectLockHtml = task.project_locked
    ? ` <span class="badge project-lock-badge" title="该项目由提交来源锁定，规划与修订不会切换到其他项目"><span class="icon project-lock-icon" aria-hidden="true">${icon("lock")}</span>已锁定项目</span>`
    : "";
  const conflictReworkHtml = Number(task.conflict_rework_count || 0) > 0 ? ` · 冲突返工：${Number(task.conflict_rework_count)}` : "";
  $("#drawer-title").innerHTML = `${esc(drawerHeading)}${task.tier ? ` <span class="badge tier-badge" data-tier="${esc(task.tier)}" title="${esc(drawerTierTitle)}">${esc(task.tier)}</span>` : ""} ${statusBadge(task.status)}`;
  $("#drawer-meta").innerHTML = `<span class="drawer-id-code">${esc(task.id)}</span> · 项目：${esc(task.project_id || "-")}${projectLockHtml}${drawerStageModel ? ` · ${esc(drawerStageModel)}` : ""} · 返工：${task.rework_count ?? 0}${conflictReworkHtml} · 更新：${esc(fmtTime(task.updated_at))}${drawerIssueHtml}${task.pr_url ? ` · <a href="${esc(task.pr_url)}" target="_blank" rel="noopener">PR #${task.pr_number}</a>` : ""}${tokMetaHtml}`;

  const allowedResumeSig = Array.isArray(task.allowed_resume_stages) ? task.allowed_resume_stages.join(",") : "";
  const actionSignature = `${taskId}|${task.status}|${task.paused_stage || ""}|${task.queue_kind || ""}|${task.holds_dev_slot ? 1 : 0}|${task.tier || ""}|${task.head_sha || ""}|${task.pr_url || ""}|${allowedResumeSig}|${task.last_question || ""}|${task.error_message || ""}|${task.can_resync_issue ? 1 : 0}|${task.issue_number || ""}|${task.release_status || ""}|${task.merged_sha || ""}`;
  if (!silent || $("#drawer-actions").dataset.signature !== actionSignature) {
    const actions = $("#drawer-actions");
    actions.dataset.taskId = taskId;
    renderDrawerActions(task);
    $("#drawer-actions").dataset.signature = actionSignature;
    const input = $("#act-text");
    if (input) {
      input.value = state.drawerDrafts.get(taskId) || "";
      input.oninput = () => {
        if (input.value) state.drawerDrafts.set(taskId, input.value);
        else state.drawerDrafts.delete(taskId);
      };
    }
  }
  $$("#drawer-tabs button").forEach((b) => {
    const selected = b.dataset.sub === state.drawerSub;
    b.classList.toggle("active", selected);
    b.setAttribute("aria-selected", selected ? "true" : "false");
    b.onclick = () => {
      state.drawerSub = b.dataset.sub;
      if (state.tab === "tasks") setHash(`tasks/${encodeURIComponent(state.drawerTaskId)}/${state.drawerSub}`);
      renderDrawerBody(task);
      $$("#drawer-tabs button").forEach((x) => { const selected = x.dataset.sub === state.drawerSub; x.classList.toggle("active", selected); x.setAttribute("aria-selected", selected ? "true" : "false"); });
    };
    b.onkeydown = (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const tabs = $$("#drawer-tabs button");
      const index = tabs.indexOf(b);
      const next = tabs[(index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
      event.preventDefault();
      next.focus();
      next.click();
    };
  });
  if (silent && state.drawerSub === "logs") {
    syncLogFileOptions(task);
  } else if (!silent || changed) {
    const body = $("#drawer-body");
    const scrollTop = body?.scrollTop || 0;
    await renderDrawerBody(task);
    if (current() && body) body.scrollTop = scrollTop;
  }
}

function renderDrawerActions(task) {
  const box = $("#drawer-actions");
  const tierRank = { S: 1, M: 2, L: 3 };
  const rawTier = String(task.tier || "").trim().toUpperCase();
  const currentTier = tierRank[rawTier] ? rawTier : "M";
  const stageLabels = {
    PLANNING: "规划 (PLANNING)",
    DEVELOPING: "开发 (DEVELOPING)",
    AUDITING: "审计 (AUDITING)",
    RELEASING: "发布验收 (RELEASING)",
  };
  const renderTierBar = (allowDowngrade) => {
    const btns = ["S", "M", "L"].map((t) => {
      const isCurrent = t === currentTier;
      const disabled = !allowDowngrade && tierRank[t] < tierRank[currentTier];
      const title = disabled ? "非规划阶段禁止降档" : (isCurrent ? `当前档位 ${t}` : `切换档位为 ${t}`);
      return `<button type="button" id="act-tier-${t}" class="btn btn-sm tier-switch-btn${isCurrent ? " is-active" : ""}" data-tier="${t}" aria-pressed="${isCurrent ? "true" : "false"}" ${disabled ? "disabled" : ""} title="${esc(title)}">${t}</button>`;
    }).join("");
    return `<div class="drawer-tier-bar" role="group" aria-label="快捷调整档位"><span class="small muted">档位：</span>${btns}${!allowDowngrade ? `<span class="small muted">（仅允许升档）</span>` : ""}</div>`;
  };
  const bindTierButtons = (allowDowngrade) => {
    ["S", "M", "L"].forEach((t) => {
      const btn = $(`#act-tier-${t}`);
      if (!btn) return;
      const disabled = !allowDowngrade && tierRank[t] < tierRank[currentTier];
      if (disabled) return;
      btn.onclick = () => {
        if (t === currentTier) return;
        withBusy(btn, () => sendTaskAction(task.id, "set_tier", t, { tier: t }));
      };
    });
  };
  const readResumeStageExtra = () => {
    const sel = $("#act-resume-stage");
    const val = sel ? String(sel.value || "").trim().toUpperCase() : "";
    return val ? { resume_stage: val } : null;
  };
  const bindReplyInput = (actionName = "reply", buttonId = "#act-reply", useResumeStage = false) => {
    const submitReply = () => {
      const input = $("#act-text");
      const txt = input ? input.value.trim() : "";
      if (!txt) return;
      const extra = useResumeStage ? readResumeStageExtra() : null;
      const btn = $(buttonId);
      if (extra) withBusy(btn, () => sendTaskAction(task.id, actionName, txt, extra));
      else withBusy(btn, () => sendTaskAction(task.id, actionName, txt));
    };
    const btn = $(buttonId);
    if (btn) btn.onclick = submitReply;
    const input = $("#act-text");
    if (input) {
      input.onkeydown = (e) => {
        if (!e || e.isComposing || e.keyCode === 229 || e.key !== "Enter") return;
        if (typeof e.preventDefault === "function") e.preventDefault();
        submitReply();
      };
    }
  };
  if (task.status === "AWAITING_GO") {
    box.innerHTML = `
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <button id="act-go" class="btn btn-ok">批准开工 (go)</button>
          ${renderTierBar(true)}
        </div>
        <div class="drawer-action-secondary">
          <button id="act-cancel" class="btn btn-danger">取消任务</button>
        </div>
      </div>
      <div class="drawer-reply-bar">
        <input id="act-text" placeholder="输入修改意见，让总指挥修订方案…">
        <button id="act-reply" class="btn btn-primary">提交修订</button>
      </div>
    `;
    $("#act-go").onclick = () => withBusy($("#act-go"), () => sendTaskAction(task.id, "go", "go"));
    $("#act-cancel").onclick = async () => { if (await confirmDialog("确定取消这个任务？", { danger: true })) withBusy($("#act-cancel"), () => sendTaskAction(task.id, "cancel", "cancel")); };
    bindTierButtons(true);
    bindReplyInput("reply", "#act-reply", false);
  } else if (task.status === "AWAITING_RELEASE") {
    const rp = task.release_plan || {};
    const shaHint = task.merged_sha ? `（已合入 ${String(task.merged_sha).slice(0, 8)}）` : "";
    box.innerHTML = `
      <div class="drawer-action-note small" style="color:var(--signal)">代码已合并${esc(shaHint)}，等待人工确认执行发布：方案 <code>${esc(rp.recipe || "-")}</code>${rp.irreversible ? "（不可撤回）" : ""}</div>
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <button id="act-release" class="btn btn-ok">执行发布 (release)</button>
        </div>
        <div class="drawer-action-secondary">
          <button id="act-skip-release" class="btn">跳过发布并归档</button>
        </div>
      </div>
    `;
    $("#act-release").onclick = async () => {
      if (await confirmDialog(`确定执行发布方案 ${rp.recipe || ""}？`)) {
        withBusy($("#act-release"), () => sendTaskAction(task.id, "release", "release"));
      }
    };
    $("#act-skip-release").onclick = async () => {
      if (await confirmDialog("确定跳过本次发布并直接归档为完成？（代码已合并，不会回滚）")) {
        withBusy($("#act-skip-release"), () => sendTaskAction(task.id, "skip_release", "跳过发布"));
      }
    };
  } else if (task.status === "RELEASE_FAILED") {
    const shaHint = task.merged_sha ? `（已合入 ${String(task.merged_sha).slice(0, 8)}，不回滚）` : "";
    box.innerHTML = `
      <div class="drawer-action-note small" style="color:var(--danger)">发布失败${esc(shaHint)}${task.error_message ? `：${esc(String(task.error_message).slice(0, 180))}` : ""}</div>
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <button id="act-release" class="btn btn-ok btn-sm">重试发布 (release)</button>
        </div>
        <div class="drawer-action-secondary">
          <button id="act-skip-release" class="btn btn-sm">跳过发布并归档</button>
        </div>
      </div>
    `;
    $("#act-release").onclick = async () => {
      if (await confirmDialog("确定基于已合并代码原地重试发布？")) {
        withBusy($("#act-release"), () => sendTaskAction(task.id, "release", "release"));
      }
    };
    $("#act-skip-release").onclick = async () => {
      if (await confirmDialog("确定跳过发布并归档为完成？")) {
        withBusy($("#act-skip-release"), () => sendTaskAction(task.id, "skip_release", "跳过发布"));
      }
    };
  } else if (task.status === "NEEDS_USER") {
    const isMerged = Boolean(task.merged_sha && String(task.merged_sha).trim());
    const pausedStage = String(task.paused_stage || "PLANNING").trim().toUpperCase();
    const allowDowngrade = !isMerged && pausedStage === "PLANNING";
    const allowedStages = Array.isArray(task.allowed_resume_stages)
      ? task.allowed_resume_stages.map((s) => String(s || "").trim().toUpperCase()).filter(Boolean)
      : [];
    const defaultStage = allowedStages.includes(pausedStage) ? pausedStage : (allowedStages[0] || "");
    const resumeSelectHtml = allowedStages.length
      ? `<label class="drawer-resume-stage"><span class="small muted">恢复阶段：</span><select id="act-resume-stage">${allowedStages.map((st) => `<option value="${esc(st)}" ${st === defaultStage ? "selected" : ""}>${esc(stageLabels[st] || st)}${st === pausedStage ? " · 当前断点" : ""}</option>`).join("")}</select></label>`
      : "";
    box.innerHTML = `
      ${task.last_question ? `<div class="drawer-action-note small" style="color:var(--signal)">暂停：${esc(task.last_question)}</div>` : ""}
      ${task.holds_dev_slot ? `<div class="drawer-action-note small" style="color:var(--signal)">提示：暂停中仍占用项目开发并发槽位以防止并发冲突；回复继续或取消任务（cancel）释放槽位。</div>` : ""}
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <button id="act-retry" class="btn btn-ok">继续 (retry)</button>
          ${resumeSelectHtml}
          ${!isMerged ? renderTierBar(allowDowngrade) : ""}
        </div>
        <div class="drawer-action-secondary">
          <button id="act-cancel" class="btn btn-danger">取消任务</button>
        </div>
      </div>
      <div class="drawer-reply-bar">
        <input id="act-text" placeholder="输入指示或回答问题，从断点继续…">
        <button id="act-reply" class="btn btn-primary">发送指示</button>
      </div>
    `;
    $("#act-retry").onclick = () => {
      const extra = readResumeStageExtra();
      if (extra) withBusy($("#act-retry"), () => sendTaskAction(task.id, "retry", "retry", extra));
      else withBusy($("#act-retry"), () => sendTaskAction(task.id, "retry", "retry"));
    };
    $("#act-cancel").onclick = async () => { if (await confirmDialog("确定取消这个任务？", { danger: true })) withBusy($("#act-cancel"), () => sendTaskAction(task.id, "cancel", "cancel")); };
    if (!isMerged) bindTierButtons(allowDowngrade);
    bindReplyInput("reply", "#act-reply", true);
  } else if (task.status === "QUEUED") {
    const isDevQ = task.queue_kind === "dev" || String(task.paused_stage || "").toUpperCase() === "DEVELOPING" || Boolean(task.plan || task.plan_json || task.has_plan_md);
    const queueLabel = isDevQ ? "排队中：等待项目开发并发槽位（前序合入主干后自动拉起）" : "排队中：等待规划并发槽位";
    box.innerHTML = `
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <span class="badge" data-tone="idle">${esc(queueLabel)}</span>
        </div>
        <div class="drawer-action-secondary">
          <button id="act-cancel" class="btn btn-danger">取消排队 (cancel)</button>
        </div>
      </div>
    `;
    $("#act-cancel").onclick = async () => { if (await confirmDialog("确定取消这个排队中的任务？", { danger: true })) withBusy($("#act-cancel"), () => sendTaskAction(task.id, "cancel", "cancel")); };
  } else if (["PLANNING", "DEVELOPING", "AUDITING", "RELEASING"].includes(task.status)) {
    box.innerHTML = `
      <div class="drawer-action-row">
        <div class="drawer-action-primary">
          <span class="badge badge-accent">运行中：${esc(task.status)}</span>
        </div>
        <div class="drawer-action-secondary">
          <button id="act-cancel" class="btn btn-danger">强停任务 (cancel)</button>
        </div>
      </div>
    `;
    $("#act-cancel").onclick = async () => { if (await confirmDialog("确定取消这个任务？", { danger: true })) withBusy($("#act-cancel"), () => sendTaskAction(task.id, "cancel", "cancel")); };
  } else {
    const issueNum = Number(task.issue_number || 0);
    const resyncBtn = task.can_resync_issue
      ? `<button id="act-resync-issue" class="btn btn-primary btn-sm" data-resync-task="${esc(task.id)}" data-resync-issue="${issueNum}">重新同步${issueNum > 0 ? ` Issue #${issueNum}` : ""}</button>`
      : "";
    const canReopen = ["DONE", "FAILED", "CANCELLED"].includes(task.status);
    const reopenBar = canReopen
      ? `<div class="drawer-reply-bar drawer-reopen-bar"><input id="act-text" placeholder="输入后续反馈以同单重开任务（将基于最新主干重新规划）…"><button id="act-reopen" class="btn btn-primary">反馈并重开</button></div>`
      : "";
    box.innerHTML = `
      <div class="drawer-terminal-bar">
        <div class="muted small">任务已进入终态（${esc(task.status)}）${task.error_message ? `：${esc(task.error_message)}` : ""}</div>
        ${resyncBtn}
      </div>
      ${reopenBar}
    `;
    const btn = $("#act-resync-issue");
    if (btn) {
      btn.onclick = () => withBusy(btn, () => resyncTaskIssue(task.id, issueNum));
    }
    if (canReopen) {
      bindReplyInput("reopen", "#act-reopen", false);
    }
  }
}

async function resyncTaskIssue(taskId, issueNumber) {
  try {
    const res = await api(`/api/tasks/${encodeURIComponent(taskId)}/resync-issue`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    const num = Number(res.issue_number || issueNumber || 0);
    toast(`已重新同步${num > 0 ? ` Issue #${num}` : ""}，新建任务 ${res.task_id}`);
    state.boardVersion = "";
    if (state.tab === "tasks") refreshTasksBoard(true);
    else render();
    if (res.task_id) {
      openTaskDrawer(res.task_id, "plan", { syncHash: state.tab === "tasks" });
    }
  } catch (err) {
    toast("重新同步失败：" + err.message, "error");
  }
}

async function sendTaskAction(taskId, action, text, extra = null) {
  try {
    const payload = { action, text, ...(extra && typeof extra === "object" ? extra : {}) };
    const res = await api(`/api/tasks/${encodeURIComponent(taskId)}/action`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (action === "reopen" || action === "reply") {
      state.drawerDrafts.delete(taskId);
    }
    const actionReceipts = {
      go: "已批准开工，开始执行交付",
      cancel: "任务已取消",
      retry: "已提交重试，任务恢复执行",
      release: "已触发执行发布",
      skip_release: "已跳过发布并归档完成",
      reply: "已发送回复",
      reopen: "已提交反馈，正在重新打开任务",
    };
    const msg = action === "set_tier" && res?.notice
      ? String(res.notice).replace(/^[^A-Za-z0-9\u4e00-\u9fff`]+/, "")
      : (res?.message || actionReceipts[action] || `已完成操作：${action}`);
    toast(msg);
    const delay = action === "set_tier" ? 50 : 600;
    setTimeout(() => {
      refreshDrawer({ silent: action !== "set_tier" });
      if (state.tab === "tasks") refreshTasksBoard(true); else render();
    }, delay);
  } catch (err) {
    if (err && err.status === 409) {
      toast("操作被拒绝：" + err.message, "error");
      refreshDrawer({ silent: false });
      if (state.tab === "tasks") refreshTasksBoard(true); else render();
      return;
    }
    toast("操作失败：" + (err?.message || "未知错误"), "error");
  }
}

async function renderDrawerBody(task) {
  const request = ++state.drawerBodyRequest;
  stopSSE();
  const body = $("#drawer-body");
  const fmtTokLocal = (value) => {
    const n = Number(value || 0);
    if (!Number.isFinite(n) || n <= 0) return "0";
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  };
  const fmtPctLocal = (rate) => {
    const r = Number(rate || 0);
    if (!Number.isFinite(r) || r <= 0) return "0.0%";
    return (r * 100).toFixed(1) + "%";
  };
  const stageMapLocal = {
    queued: "排队待规划",
    dev_queued: "排队待开发",
    triage: "需求分诊",
    plan: "方案规划",
    plan_review: "方案复核",
    dev: "代码开发",
    audit: "代码审计",
    release: "验收发布",
    inspect: "定时巡检",
    other: "其他",
  };
  const stageLbl = (s) => {
    const k = String(s || "other");
    return Object.prototype.hasOwnProperty.call(stageMapLocal, k) ? stageMapLocal[k] : k;
  };
  const renderStageBarHtml = (usage, compact = false) => {
    const stages = usage?.by_stage || [];
    const totals = usage?.totals || {};
    if (!stages.length || !Number(totals.total_tokens || 0)) return "";
    const segs = stages.map((st) => {
      const pct = Math.max(0, Number(st.share_pct || 0));
      return `<div class="tok-bar-seg" data-stage="${esc(st.stage)}" style="width:${pct}%" title="${esc(stageLbl(st.stage))}：总 ${esc(fmtTokLocal(st.total_tokens))} / 非缓存 ${esc(fmtTokLocal(st.non_cached_tokens))}（${pct.toFixed(1)}%）"></div>`;
    }).join("");
    const legend = stages.map((st) => `<span class="tok-legend-item"><span class="tok-dot" data-stage="${esc(st.stage)}"></span><span>${esc(stageLbl(st.stage))}</span><span class="mono">${esc(fmtTokLocal(st.total_tokens))}</span><span class="muted">(${Number(st.share_pct || 0).toFixed(1)}%)</span></span>`).join("");
    return `<div class="tok-stage-card">
      <div class="tok-stage-head">
        <span class="small"><strong>各环节 Token 占比</strong> · 总 <span class="mono">${esc(fmtTokLocal(totals.total_tokens))}</span> / 非缓存 <span class="mono">${esc(fmtTokLocal(totals.non_cached_tokens))}</span></span>
        ${compact ? `<button type="button" class="btn btn-sm btn-ghost" id="btn-open-tokens-tab">查看明细</button>` : `<span class="muted small">缓存命中 ${esc(fmtPctLocal(totals.cache_hit_rate))}</span>`}
      </div>
      <div class="tok-bar" role="img" aria-label="各环节 Token 占比条">${segs}</div>
      <div class="tok-legend">${legend}</div>
    </div>`;
  };
  const renderReleaseSectionHtml = (task) => {
    const rp = task.release_plan && typeof task.release_plan === "object" ? task.release_plan : null;
    const rr = task.release_result && typeof task.release_result === "object" ? task.release_result : null;
    const rtext = String(task.release_text || "").trim();
    if (!rp && !rr && !rtext && !task.merged_sha) return "";
    const safeUrl = (u) => (typeof u === "string" && /^https?:\/\//i.test(u.trim()) ? u.trim() : "");
    const triggerMap = {
      after_merge: "合并后自动执行 (after_merge)",
      manual: "合并后人工触发 (manual)",
      none: "仅合并，不触发发布 (none)",
    };
    const relStatusMap = {
      awaiting: ["待发布", "signal"],
      running: ["发布中", "run"],
      legacy_running: ["部署中", "run"],
      succeeded: ["发布成功", "ok"],
      failed: ["发布失败", "danger"],
      skipped: ["已跳过", "idle"],
    };
    const [stLbl, stTone] = relStatusMap[task.release_status] || [task.release_status || "", "idle"];
    const runUrl = safeUrl(rr?.run_url);
    const releaseUrl = safeUrl(rr?.release_url);
    const verify = rr && rr.verify && typeof rr.verify === "object" ? rr.verify : null;
    let verifyHtml = "";
    if (verify) {
      const vBadge = verify.passed
        ? `<span class="badge" data-tone="ok">产物核验通过</span>`
        : `<span class="badge" data-tone="danger">产物核验失败</span>`;
      const parts = [];
      const ra = verify.release_assets;
      if (ra && Array.isArray(ra.expected) && ra.expected.length) {
        parts.push(`Release 附件：匹配 ${(ra.matched || []).join(", ") || "无"}${(ra.missing || []).length ? ` · 缺失 ${ra.missing.join(", ")}` : ""}`);
      }
      const art = verify.artifacts;
      if (art && Array.isArray(art.expected) && art.expected.length) {
        parts.push(`Run 产物：匹配 ${(art.matched || []).join(", ") || "无"}${(art.missing || []).length ? ` · 缺失 ${art.missing.join(", ")}` : ""}`);
      }
      if (Array.isArray(verify.errors) && verify.errors.length) {
        parts.push(verify.errors.join("；"));
      }
      verifyHtml = `<div class="release-row">${vBadge} <span class="small">${esc(parts.join(" | ") || "")}</span></div>`;
    }
    return `<div class="release-card">
      <div class="release-card-head">
        <strong>发布计划与执行结果</strong>
        ${stLbl ? `<span class="badge" data-tone="${stTone}">${esc(stLbl)}</span>` : ""}
      </div>
      ${rtext ? `<div class="release-row small"><span class="muted">发布说明：</span>${esc(rtext)}</div>` : ""}
      ${rp ? `<div class="release-row small"><span class="muted">方案：</span><code>${esc(rp.recipe || "-")}</code> · <span class="muted">触发：</span>${esc(triggerMap[rp.trigger] || rp.trigger || "-")}${rp.irreversible ? ` · <span class="badge" data-tone="signal">不可撤回</span>` : ""}${rp.forced_manual ? ` <span class="muted">（已默认保护为手动）</span>` : ""}</div>` : ""}
      ${rp && rp.params && Object.keys(rp.params).length ? `<div class="release-row small"><span class="muted">参数：</span><code>${esc(JSON.stringify(rp.params))}</code></div>` : ""}
      ${task.merged_sha ? `<div class="release-row small"><span class="muted">合并 SHA：</span><code>${esc(String(task.merged_sha).slice(0, 12))}</code></div>` : ""}
      ${rr && rr.summary ? `<div class="release-row small"><span class="muted">执行摘要：</span>${esc(rr.summary)}</div>` : ""}
      ${rr && rr.error ? `<div class="release-row small" style="color:var(--danger)"><span class="muted">失败原因：</span>${esc(rr.error)}</div>` : ""}
      ${(runUrl || releaseUrl) ? `<div class="release-row small">${runUrl ? `<a href="${esc(runUrl)}" target="_blank" rel="noopener">查看 Workflow Run #${Number(rr.run_id || 0)}</a>` : ""}${runUrl && releaseUrl ? " · " : ""}${releaseUrl ? `<a href="${esc(releaseUrl)}" target="_blank" rel="noopener">查看 Release ${esc(rr.release_tag || "")}</a>` : ""}</div>` : ""}
      ${verifyHtml}
      ${rr && rr.failed_log_tail ? `<div class="release-row"><div class="small muted">失败日志末尾：</div><pre class="plan-box release-log-tail">${esc(rr.failed_log_tail)}</pre></div>` : ""}
    </div>`;
  };
  const isDevQueued = task.status === "QUEUED" && (
    task.queue_kind === "dev"
    || String(task.paused_stage || "").toUpperCase() === "DEVELOPING"
    || Boolean(task.plan || task.plan_json || task.has_plan_md)
  );
  const renderPlanCrossReviewCard = (planObj) => {
    const rev = planObj && typeof planObj === "object" && planObj._review && typeof planObj._review === "object" ? planObj._review : null;
    if (!rev) return "";
    const statusMap = {
      approve: ["复核通过", "ok"],
      pass: ["复核通过", "ok"],
      approved: ["复核通过", "ok"],
      revise: ["建议修订", "signal"],
      skipped: ["已跳过", "idle"],
      error: ["复核异常", "danger"],
    };
    const rawSt = String(rev.status || "").toLowerCase();
    const [stLbl, stTone] = statusMap[rawSt] || [rev.status || "未知", "idle"];
    const metaParts = [
      rev.model ? `模型 ${rev.model}` : "",
      rev.effort ? `effort ${rev.effort}` : "",
      typeof rev.duration_sec === "number" ? `${rev.duration_sec.toFixed(1)}s` : "",
    ].filter(Boolean);
    const issues = Array.isArray(rev.issues) ? rev.issues : [];
    const sevMap = { blocker: ["阻断", "danger"], major: ["重要", "danger"], minor: ["建议", "signal"], info: ["提示", "idle"] };
    const issuesHtml = issues.length ? `
      <div class="review-subsection">
        <div class="review-sub-title">问题清单（${issues.length}）</div>
        <div class="review-issue-list">
          ${issues.map((it) => {
            const sev = String(it?.severity || "info").toLowerCase();
            const [sLbl, sTone] = sevMap[sev] || [sev, "idle"];
            return `<div class="review-issue-item">
              <div class="review-issue-head"><span class="badge" data-tone="${sTone}">${esc(sLbl)}</span><strong>${esc(it?.point || "")}</strong></div>
              ${it?.evidence ? `<div class="small muted">依据：${esc(it.evidence)}</div>` : ""}
              ${it?.suggestion ? `<div class="small">建议：${esc(it.suggestion)}</div>` : ""}
            </div>`;
          }).join("")}
        </div>
      </div>` : "";
    const responses = Array.isArray(rev.responses) ? rev.responses.filter(Boolean) : [];
    const responsesHtml = responses.length ? `
      <div class="review-subsection">
        <div class="review-sub-title">修订回应（${responses.length}）</div>
        <ul class="review-bullets">${responses.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
      </div>` : "";
    return `<div class="review-card" data-review-kind="plan_review">
      <div class="review-card-head">
        <div class="review-card-title">
          <strong>方案交叉复核</strong>
          <span class="badge" data-tone="${stTone}">${esc(stLbl)}</span>
          ${rev.revised ? `<span class="badge" data-tone="ok">已修订</span>` : ""}
        </div>
        ${metaParts.length ? `<span class="small muted mono">${esc(metaParts.join(" · "))}</span>` : ""}
      </div>
      ${rev.summary ? `<div class="review-summary small">${esc(rev.summary)}</div>` : ""}
      ${rev.reason ? `<div class="small muted">说明：${esc(rev.reason)}</div>` : ""}
      ${rev.revise_error ? `<div class="small" style="color:var(--danger)">修订异常：${esc(rev.revise_error)}</div>` : ""}
      ${issuesHtml}
      ${responsesHtml}
    </div>`;
  };
  const renderStageReviewCard = (review, headingLabel) => {
    if (!review || typeof review !== "object") return "";
    const verdictMap = {
      approved: ["通过", "ok"],
      ok: ["验收通过", "ok"],
      changes_requested: ["打回修改", "danger"],
      needs_user: ["待人工拍板", "signal"],
      blocked: ["已阻塞", "danger"],
    };
    const finalVerdict = String(review.final_verdict || review.status || "unknown");
    const modelVerdict = review.model_verdict ? String(review.model_verdict) : "";
    const [vLbl, vTone] = verdictMap[finalVerdict] || [finalVerdict, "idle"];
    const overriddenByTests = review.overridden_by_tests === true;
    const overridden = overriddenByTests || Boolean(modelVerdict && modelVerdict !== finalVerdict);
    const metaParts = [
      review.round ? `第 ${review.round} 轮` : "",
      review.model ? `${review.model}` : "",
      review.effort ? `${review.effort}` : "",
      typeof review.duration_sec === "number" && review.duration_sec > 0 ? `${review.duration_sec.toFixed(1)}s` : "",
    ].filter(Boolean);
    const blocking = Array.isArray(review.blocking_issues) ? review.blocking_issues.filter(Boolean) : [];
    const checks = Array.isArray(review.acceptance_checks) ? review.acceptance_checks.filter(Boolean) : [];
    const notes = Array.isArray(review.non_blocking_notes) ? review.non_blocking_notes.filter(Boolean) : [];
    const testBadge = typeof review.test_passed === "boolean"
      ? `<span class="badge" data-tone="${review.test_passed ? "ok" : "danger"}">${review.test_passed ? "独立测试通过" : "独立测试未通过"}</span>`
      : "";
    let overrideReason = "";
    if (overridden) {
      if (overriddenByTests) {
        overrideReason = "编排器独立测试未通过，已强制否决";
      } else if (review.override_reason) {
        overrideReason = String(review.override_reason);
      } else if (String(review.source || "") === "release_acceptance" && !checks.length) {
        overrideReason = "未提供实测验收执行证据，编排器护栏已拦截";
      } else {
        overrideReason = "编排器护栏规则不满足，已改写裁决";
      }
    }
    const overrideCallout = overridden
      ? `<div class="review-override-banner small">模型原意见：<code>${esc(modelVerdict || "approved")}</code> -&gt; 最终裁决：<code>${esc(finalVerdict)}</code>（${esc(overrideReason)}）</div>`
      : "";
    return `<div class="review-card" data-review-kind="${esc(review.source || review.stage || "review")}">
      <div class="review-card-head">
        <div class="review-card-title">
          <strong>${esc(headingLabel)}</strong>
          <span class="badge" data-tone="${vTone}">${esc(vLbl)}</span>
          ${testBadge}
        </div>
        ${metaParts.length ? `<span class="small muted mono">${esc(metaParts.join(" · "))}</span>` : ""}
      </div>
      ${overrideCallout}
      ${review.summary ? `<div class="review-summary small">${esc(review.summary)}</div>` : ""}
      ${blocking.length ? `<div class="review-subsection"><div class="review-sub-title">阻塞项（${blocking.length}）</div><ul class="review-bullets review-bullets-danger">${blocking.map((i) => `<li>${esc(i)}</li>`).join("")}</ul></div>` : ""}
      ${checks.length ? `<div class="review-subsection"><div class="review-sub-title">实测验收检查项（${checks.length}）</div><ul class="review-bullets">${checks.map((c) => `<li>${esc(c)}</li>`).join("")}</ul></div>` : ""}
      ${notes.length ? `<div class="review-subsection"><div class="review-sub-title">非阻塞建议（${notes.length}）</div><ul class="review-bullets">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></div>` : ""}
    </div>`;
  };
  const renderTestRunsCard = (testRuns) => {
    const runs = Array.isArray(testRuns) ? testRuns.filter((r) => r && typeof r === "object") : [];
    if (!runs.length) return "";
    const latest = runs[runs.length - 1];
    const ordered = runs.slice().reverse();
    return `<div class="review-card test-runs-card" data-review-kind="test_runs">
      <div class="review-card-head">
        <div class="review-card-title">
          <strong>编排器独立测试证据</strong>
          <span class="badge" data-tone="${latest.passed ? "ok" : "danger"}">${latest.passed ? "最近一轮通过" : "最近一轮失败"}</span>
        </div>
        <span class="small muted mono">共 ${runs.length} 轮</span>
      </div>
      <div class="test-run-list">
        ${ordered.map((run) => {
          const cmds = Array.isArray(run.commands) ? run.commands : [];
          const cmdHtml = cmds.length
            ? `<div class="test-run-cmds">${cmds.map((c) => `<span class="badge mono" data-tone="${c.passed ? "ok" : "danger"}">${esc(c.command || "-")} (rc=${c.exit_code ?? "?"})</span>`).join(" ")}</div>`
            : "";
          const tailHtml = run.output_tail
            ? `<details class="test-run-details"><summary class="small">查看失败输出尾部</summary><pre class="plan-box test-run-tail">${esc(run.output_tail)}</pre></details>`
            : "";
          return `<div class="test-run-item">
            <div class="test-run-head">
              <div class="review-card-title">
                <span class="badge" data-tone="${run.passed ? "ok" : "danger"}">${run.passed ? "通过" : "失败"}</span>
                <span class="mono small">第 ${Number(run.round || 1)} 轮 · ${esc(run.stage || "")} · rc=${run.exit_code ?? "?"}</span>
              </div>
              <span class="small muted">${esc(fmtTime(run.at))}</span>
            </div>
            ${run.summary ? `<div class="small review-summary">${esc(run.summary)}</div>` : ""}
            ${cmdHtml}
            ${tailHtml}
          </div>`;
        }).join("")}
      </div>
    </div>`;
  };
  if (state.drawerSub === "plan") {
    const defaultPlanText = task.status === "QUEUED"
      ? (isDevQueued
        ? "方案已确认，任务正在排队等待项目开发并发槽位，前序任务合入主干后将自动基于最新主干拉起开发。"
        : "任务正在排队等待规划并发槽位，获取槽位后将自动开始分诊与方案规划。")
      : "尚未生成方案。";
    const planText = task.plan_md || (task.plan ? JSON.stringify(task.plan, null, 2) : defaultPlanText);
    const stageStrip = renderStageBarHtml(task.token_usage, true);
    const releaseCard = renderReleaseSectionHtml(task);
    const planReviewCard = renderPlanCrossReviewCard(task.plan);
    const auditCard = task.audit_review ? renderStageReviewCard(task.audit_review, "代码审计结论") : "";
    const releaseReviewCard = task.release_review ? renderStageReviewCard(task.release_review, "发布前实测验收结论") : "";
    const lastRevSrc = String(task.last_review?.source || "").trim();
    const isPendingMergeQueueReview = Boolean(
      task.last_review
      && ["rebase_conflict", "merge_conflict", "rebase_test_failed", "merge_test_failed"].includes(lastRevSrc)
      && String(task.last_review.status || "").trim() !== "approved"
      && !task.merged_sha
      && task.status !== "DONE"
      && (
        task.status === "DEVELOPING"
        || (task.status === "NEEDS_USER" && String(task.paused_stage || "").toUpperCase() === "DEVELOPING")
        || !task.release_review
      )
    );
    const mergeQueueCard = isPendingMergeQueueReview
      ? renderStageReviewCard(
          task.last_review,
          (lastRevSrc === "rebase_conflict" || lastRevSrc === "merge_conflict") ? "合并队列冲突拦截" : "Rebase 后测试拦截",
        )
      : "";
    const legacyReviewCard = (!auditCard && !releaseReviewCard && !mergeQueueCard && task.last_review)
      ? renderStageReviewCard(
          task.last_review,
          task.last_review?.source === "release_acceptance" ? "发布前实测验收结论" : "最近一次审查结论",
        )
      : "";
    const testRunsCard = renderTestRunsCard(task.test_runs);
    const renderPlainProgressCard = () => {
      const badges = [];
      const runs = Array.isArray(task.test_runs) ? task.test_runs.filter((r) => r && typeof r === "object") : [];
      if (runs.length) {
        const latestRun = runs[runs.length - 1];
        badges.push(
          latestRun.passed
            ? `<span class="badge" data-tone="ok">自动测试已通过</span>`
            : `<span class="badge" data-tone="danger">自动测试未通过</span>`,
        );
      }
      if (task.audit_review && typeof task.audit_review === "object") {
        const av = String(task.audit_review.final_verdict || task.audit_review.status || "").trim();
        if (av === "approved") badges.push(`<span class="badge" data-tone="ok">代码审查已通过</span>`);
        else if (av === "changes_requested") badges.push(`<span class="badge" data-tone="danger">代码审查待修改</span>`);
        else if (av === "needs_user") badges.push(`<span class="badge" data-tone="signal">代码审查待确认</span>`);
        else if (av === "blocked") badges.push(`<span class="badge" data-tone="danger">代码审查已阻塞</span>`);
      }
      if (isPendingMergeQueueReview) {
        badges.push(`<span class="badge" data-tone="danger">合并前校验待处理</span>`);
      }
      if (task.release_review && typeof task.release_review === "object") {
        const rv = String(task.release_review.final_verdict || task.release_review.status || "").trim();
        if (rv === "ok" || rv === "approved") badges.push(`<span class="badge" data-tone="ok">上线验收已通过</span>`);
        else if (rv === "changes_requested") badges.push(`<span class="badge" data-tone="danger">上线验收未通过</span>`);
        else if (rv === "needs_user") badges.push(`<span class="badge" data-tone="signal">上线验收待确认</span>`);
        else if (rv === "blocked") badges.push(`<span class="badge" data-tone="danger">上线验收已阻塞</span>`);
      }
      const relSt = String(task.release_status || "").trim().toLowerCase();
      if (relSt === "succeeded") {
        badges.push(`<span class="badge" data-tone="ok">已自动发布上线</span>`);
      } else if (relSt === "awaiting" || task.status === "AWAITING_RELEASE") {
        badges.push(`<span class="badge" data-tone="signal">代码已合并，等待确认发布</span>`);
      } else if (relSt === "running" || relSt === "legacy_running") {
        badges.push(`<span class="badge" data-tone="run">正在发布上线</span>`);
      } else if (relSt === "failed" || task.status === "RELEASE_FAILED") {
        badges.push(`<span class="badge" data-tone="danger">发布失败</span>`);
      } else if (relSt === "skipped") {
        badges.push(`<span class="badge" data-tone="idle">代码已合并，跳过发布</span>`);
      } else if (task.merged_sha) {
        badges.push(`<span class="badge" data-tone="ok">代码已合并</span>`);
      }
      const releaseNote = String(task.release_review?.release_note || "").trim();
      if (!badges.length && !releaseNote) return "";
      return `<div class="plain-progress-card">
        <div class="plain-progress-head"><strong>交付进展</strong></div>
        ${badges.length ? `<div class="plain-progress-badges">${badges.join("")}</div>` : ""}
        ${releaseNote ? `<div class="plain-progress-note small">${esc(releaseNote)}</div>` : ""}
      </div>`;
    };
    const plainProgressHtml = renderPlainProgressCard();
    const userBrief = String(task.plan?.user_brief || "").trim();
    const userBriefHtml = userBrief
      ? `<div class="field user-brief-field"><label>方案说明</label><div class="user-brief-card">${renderMarkdown(userBrief)}</div></div>`
      : "";
    const techPlanSummary = planReviewCard
      ? "查看底层技术方案与交叉复核（供开发/审计参考）"
      : "查看底层技术方案（供开发/审计参考）";
    const techPlanHtml = userBrief
      ? `<details class="tech-plan-details">
          <summary>${techPlanSummary}</summary>
          <div class="tech-plan-body">
            ${planReviewCard}
            <div class="field"><label>底层技术方案 (plan.md)</label>${renderMarkdown(planText)}</div>
          </div>
        </details>`
      : `${planReviewCard}
      <div class="field"><label>完整方案 (plan.md)</label>${renderMarkdown(planText)}</div>`;
    const execInnerHtml = [
      stageStrip,
      releaseCard,
      mergeQueueCard,
      auditCard,
      releaseReviewCard,
      legacyReviewCard,
      testRunsCard,
    ].filter(Boolean).join("");
    const runsForAlert = Array.isArray(task.test_runs) ? task.test_runs.filter((r) => r && typeof r === "object") : [];
    const latestTestFailed = runsForAlert.length > 0 && runsForAlert[runsForAlert.length - 1]?.passed === false;
    const auditFailed = Boolean(
      task.audit_review
      && typeof task.audit_review === "object"
      && String(task.audit_review.final_verdict || task.audit_review.status || "").trim() !== "approved",
    );
    const releaseReviewFailed = Boolean(
      task.release_review
      && typeof task.release_review === "object"
      && !["ok", "approved"].includes(String(task.release_review.final_verdict || task.release_review.status || "").trim()),
    );
    const legacyReviewFailed = Boolean(
      legacyReviewCard
      && task.last_review
      && !["ok", "approved"].includes(String(task.last_review.final_verdict || task.last_review.status || "").trim()),
    );
    const releaseFailed = String(task.release_status || "").trim().toLowerCase() === "failed" || task.status === "RELEASE_FAILED";
    const shouldExpandExecDetails = task.status !== "DONE" && (
      isPendingMergeQueueReview
      || releaseFailed
      || auditFailed
      || releaseReviewFailed
      || legacyReviewFailed
      || latestTestFailed
    );
    const techExecHtml = execInnerHtml
      ? `<details class="tech-exec-details"${shouldExpandExecDetails ? " open" : ""}>
          <summary>查看工程审查、测试与发布技术详情（供开发/审计参考）</summary>
          <div class="tech-exec-body">
            ${execInnerHtml}
          </div>
        </details>`
      : "";
    body.innerHTML = `
      ${userBriefHtml}
      ${plainProgressHtml}
      <div class="field"><label>原始需求</label><div class="plan-box">${esc(task.request_text)}</div></div>
      ${techPlanHtml}
      ${techExecHtml}
    `;
    const openTokBtn = $("#btn-open-tokens-tab");
    if (openTokBtn) {
      openTokBtn.onclick = () => {
        const tokTabBtn = $$("#drawer-tabs button").find((b) => b.dataset.sub === "tokens");
        if (tokTabBtn) tokTabBtn.click();
      };
    }
  } else if (state.drawerSub === "tokens") {
    const usage = task.token_usage || {};
    const totals = usage.totals || {};
    const byStage = usage.by_stage || [];
    const steps = usage.steps || [];
    if (!steps.length && !Number(totals.total_tokens || 0)) {
      body.innerHTML = `<div class="card empty-state">该任务暂无 Token 消耗记录</div>`;
      return;
    }
    const estBanner = usage.has_estimated
      ? `<div class="tok-note">提示：包含由历史截断日志按同一会话相邻累计差值估算的记录（已标记「估算」）。</div>`
      : "";
    const stageRows = byStage.map((st) => `
      <tr>
        <td><span class="tok-legend-item"><span class="tok-dot" data-stage="${esc(st.stage)}"></span><strong>${esc(stageLbl(st.stage))}</strong></span></td>
        <td class="mono">${st.calls || 0}</td>
        <td class="mono">${esc(fmtTokLocal(st.total_tokens))}</td>
        <td class="mono">${esc(fmtTokLocal(st.non_cached_tokens))}</td>
        <td class="mono">${esc(fmtPctLocal(st.cache_hit_rate))}</td>
        <td class="mono">${esc(fmtTokLocal(st.output_tokens))}${Number(st.reasoning_tokens || 0) > 0 ? `<span class="tok-sub">思考 ${esc(fmtTokLocal(st.reasoning_tokens))}</span>` : ""}</td>
        <td class="mono">${Number(st.duration_sec || 0).toFixed(1)}s</td>
        <td class="mono">${Number(st.share_pct || 0).toFixed(1)}%</td>
      </tr>
    `).join("");
    const stepRows = steps.map((s) => `
      <tr>
        <td><code>${esc(s.step_label || s.stage)}</code></td>
        <td><span class="badge">${esc(stageLbl(s.stage))}</span></td>
        <td><code>${esc(s.model || "-")}</code><span class="tok-sub">${esc(s.cli || "")}${s.effort ? ` · ${esc(s.effort)}` : ""}</span></td>
        <td class="mono">${esc(fmtTokLocal(s.total_tokens))}</td>
        <td class="mono">${esc(fmtTokLocal(s.non_cached_tokens))}</td>
        <td class="mono">${esc(fmtTokLocal(s.cached_input_tokens))}<span class="tok-sub">命中 ${esc(fmtPctLocal(s.cache_hit_rate))}</span></td>
        <td class="mono">${esc(fmtTokLocal(s.output_tokens))}${Number(s.reasoning_tokens || 0) > 0 ? `<span class="tok-sub">思考 ${esc(fmtTokLocal(s.reasoning_tokens))}</span>` : ""}</td>
        <td class="mono">${Number(s.duration_sec || 0).toFixed(1)}s</td>
        <td><span class="badge">${esc(s.status || "ok")}</span>${s.estimated || s.source === "backfill_estimated" ? ` <span class="badge tok-est-badge" title="历史截断日志估算">估算</span>` : ""}</td>
      </tr>
    `).join("");
    body.innerHTML = `
      <div class="tok-stats-row">
        <div class="stat-card"><div class="stat-label">总吞吐 Tokens（含缓存）</div><div class="stat-value" style="font-size:20px">${esc(fmtTokLocal(totals.total_tokens))}</div><div class="tok-stat-sub">输入 ${esc(fmtTokLocal(totals.input_tokens))} · 输出 ${esc(fmtTokLocal(totals.output_tokens))}</div></div>
        <div class="stat-card"><div class="stat-label">非缓存净 Tokens</div><div class="stat-value" style="font-size:20px">${esc(fmtTokLocal(totals.non_cached_tokens))}</div><div class="tok-stat-sub">新输入 ${esc(fmtTokLocal(totals.uncached_input_tokens))} + 写缓存 ${esc(fmtTokLocal(totals.cache_write_tokens))} + 输出</div></div>
        <div class="stat-card"><div class="stat-label">Prompt 缓存命中率</div><div class="stat-value" style="font-size:20px">${esc(fmtPctLocal(totals.cache_hit_rate))}</div><div class="tok-stat-sub">缓存读取 ${esc(fmtTokLocal(totals.cached_input_tokens))}</div></div>
        <div class="stat-card"><div class="stat-label">调用轮次 / 总耗时</div><div class="stat-value" style="font-size:20px">${totals.calls || 0} 次</div><div class="tok-stat-sub">累计 ${Number(totals.duration_sec || 0).toFixed(1)}s${Number(totals.reasoning_tokens || 0) > 0 ? ` · 思考 ${esc(fmtTokLocal(totals.reasoning_tokens))}` : ""}</div></div>
      </div>
      ${estBanner}
      ${renderStageBarHtml(usage, false)}
      <h3 style="margin:12px 0 8px">按环节汇总</h3>
      <div class="table-wrap">
        <table>
          <thead><tr><th>环节</th><th>轮次</th><th>总 Tokens</th><th>非缓存</th><th>缓存命中</th><th>输出 / 思考</th><th>耗时</th><th>占比</th></tr></thead>
          <tbody>${stageRows}</tbody>
        </table>
      </div>
      <h3 style="margin:12px 0 8px">逐轮调用明细</h3>
      <div class="table-wrap">
        <table>
          <thead><tr><th>步骤</th><th>环节</th><th>模型</th><th>总 Tokens</th><th>非缓存</th><th>缓存读取</th><th>输出 / 思考</th><th>耗时</th><th>状态</th></tr></thead>
          <tbody>${stepRows}</tbody>
        </table>
      </div>
    `;
  } else if (state.drawerSub === "logs") {
    const files = (task.log_files || []).slice().reverse();
    const opts = [
      `<option value="">自动追踪最新日志</option>`,
      ...files.map((f) => `<option value="${esc(f)}" ${state.selectedLogFile === f ? "selected" : ""}>${esc(f)}</option>`),
    ].join("");
    body.innerHTML = `
      <div class="logs-panel">
        <div class="toolbar">
          <div class="toolbar-group">
            <select id="log-file-sel" style="width:auto">${opts}</select>
            <button type="button" id="btn-load-older-logs" class="btn btn-sm hidden">加载更早日志</button>
            <label style="display:inline-flex;align-items:center;gap:5px;margin:0"><input type="checkbox" id="chk-raw" style="width:auto" ${state.rawLogs ? "checked" : ""}>原始日志</label>
            <label style="display:inline-flex;align-items:center;gap:5px;margin:0"><input type="checkbox" id="chk-scroll" style="width:auto" ${state.autoScroll ? "checked" : ""}>自动滚动</label>
          </div>
        </div>
        <div id="log-terminal" class="terminal">${task.status === "QUEUED" && !files.length ? (isDevQueued ? "任务正在排队等待项目开发并发槽位，前序任务合入主干获取槽位后将自动输出开发实时日志。" : "任务正在排队等待规划并发槽位，获取槽位开始规划后将自动输出实时日志。") : "加载日志中…"}</div>
      </div>
    `;
    const startLogSource = () => {
      if (isStaticLogMode(task, state.selectedLogFile)) {
        loadStaticLogs(task.id);
      } else {
        connectLogSSE(task.id);
      }
    };
    const olderBtn = $("#btn-load-older-logs");
    if (olderBtn) olderBtn.onclick = () => loadOlderLogs(task.id);
    $("#log-file-sel").onchange = (e) => {
      state.selectedLogFile = e.target.value;
      startLogSource();
    };
    $("#chk-raw").onchange = (e) => {
      state.rawLogs = e.target.checked;
      startLogSource();
    };
    $("#chk-scroll").onchange = (e) => {
      state.autoScroll = e.target.checked;
    };
    if (task.status !== "QUEUED" || files.length) {
      startLogSource();
    }
  } else if (state.drawerSub === "diff") {
    body.innerHTML = `<div class="muted">读取代码变更中…</div>`;
    try {
      const d = await api(`/api/tasks/${encodeURIComponent(task.id)}/diff`);
      if (request !== state.drawerBodyRequest || task.id !== state.drawerTaskId) return;
      const sourceMeta = {
        worktree_vs_base: ["工作区 vs 基线", "run"],
        committed_range: ["已提交范围", "ok"],
        merged_commit: ["已合并提交", "ok"],
        unavailable: ["暂不可用", "idle"],
      };
      const srcKey = String(d?.source || (d?.available === false ? "unavailable" : "worktree_vs_base"));
      const [srcLabel, srcTone] = sourceMeta[srcKey] || [srcKey, "idle"];
      const untracked = Array.isArray(d?.untracked_files) ? d.untracked_files : [];
      const binaries = Array.isArray(d?.binary_files) ? d.binary_files : [];
      const fileCount = Number(d?.file_count || 0);
      const linesAdded = Number(d?.lines_added || 0);
      const linesDeleted = Number(d?.lines_deleted || 0);
      const safePrUrl = typeof task.pr_url === "string" && /^https?:\/\//i.test(task.pr_url.trim()) ? task.pr_url.trim() : "";

      const metaBar = `
        <div class="diff-meta-bar">
          <div class="diff-meta-left">
            <span class="badge" data-tone="${srcTone}">${esc(srcLabel)}</span>
            ${d?.range_label ? `<code class="mono small">${esc(d.range_label)}</code>` : ""}
            ${d?.available !== false ? `<span class="small mono">${fileCount} 文件 · <span class="diff-stat-add">+${linesAdded}</span> / <span class="diff-stat-del">-${linesDeleted}</span></span>` : ""}
            ${untracked.length ? `<span class="badge" data-tone="signal">含 ${untracked.length} 个未跟踪新文件</span>` : ""}
          </div>
          ${binaries.length ? `<div class="small muted">二进制文件（${binaries.length}）：<code>${esc(binaries.slice(0, 6).join(", "))}${binaries.length > 6 ? " …" : ""}</code></div>` : ""}
        </div>
      `;
      if (d && d.available === false) {
        const prHint = safePrUrl
          ? `<div class="small" style="margin-top:8px"><a href="${esc(safePrUrl)}" target="_blank" rel="noopener">前往关联 PR #${Number(task.pr_number || 0) || ""} 查看精确变更</a></div>`
          : "";
        body.innerHTML = `${metaBar}<div class="card diff-unavailable"><div class="small">${esc(d.unavailable_reason || "暂无可用代码变更")}</div>${prHint}</div>`;
        return;
      }
      const truncBanner = d?.truncated
        ? `<div class="diff-trunc-banner small">提示：代码变更内容超出预览上限，已安全截断展示。${safePrUrl ? ` <a href="${esc(safePrUrl)}" target="_blank" rel="noopener">在 PR 中查看完整 Diff</a>` : ""}</div>`
        : "";
      const rawDiff = String(d?.diff || "");
      const formatted = (rawDiff || "当前工作区暂无代码变更").split("\n").map((line) => {
        if (line.startsWith("diff --git ")) return `<span class="diff-file">${esc(line)}</span>`;
        if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add">${esc(line)}</span>`;
        if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del">${esc(line)}</span>`;
        if (line.startsWith("@@")) return `<span class="diff-hunk">${esc(line)}</span>`;
        return esc(line);
      }).join("\n");
      body.innerHTML = `${metaBar}${truncBanner}<div class="diff-box">${formatted}</div>`;
    } catch (err) {
      if (request !== state.drawerBodyRequest || task.id !== state.drawerTaskId) return;
      body.innerHTML = `<div class="muted">暂无可用代码变更（${esc(err.message)}）</div>`;
    }
  } else {
    const events = task.events || [];
    body.innerHTML = events.length ? `
      <table>
        <thead><tr><th>时间</th><th>阶段</th><th>事件</th><th>摘要</th></tr></thead>
        <tbody>
          ${events.map((ev) => `
            <tr>
              <td class="muted small">${esc(fmtTime(ev.created_at))}</td>
              <td><span class="badge">${esc(ev.stage)}</span></td>
              <td>${esc(ev.kind)}</td>
              <td>${esc(ev.summary)}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    ` : `<div class="muted">暂无事件记录</div>`;
  }
}

function isStaticLogMode(task, selectedFile = state.selectedLogFile) {
  if (!task) return false;
  const termSet = typeof TERMINAL_STATES !== "undefined"
    ? TERMINAL_STATES
    : new Set(["DONE", "FAILED", "RELEASE_FAILED", "CANCELLED"]);
  if (termSet.has(task.status) || task.status === "QUEUED") return true;
  const files = Array.isArray(task.log_files) ? task.log_files : [];
  const latestFile = task.latest_log_file || (files.length ? files[files.length - 1] : "");
  if (selectedFile && latestFile && selectedFile !== latestFile) return true;
  return false;
}

function makeLogLineNode(txt) {
  const div = document.createElement("div");
  const line = String(txt ?? "");
  const low = line.toLowerCase();
  if (low.includes("at capacity") || low.includes("warning")) div.className = "log-cap";
  else if (low.includes("error") || low.includes("failed")) div.className = "log-err";
  else if (low.includes("passed") || low.includes("finished")) div.className = "log-ok";
  div.textContent = line;
  return div;
}

function syncOlderLogsButton() {
  const btn = $("#btn-load-older-logs");
  if (!btn || !btn.classList) return;
  const cursor = state.logCursor;
  btn.classList.toggle("hidden", !(cursor && cursor.hasMore));
  btn.disabled = Boolean(cursor && cursor.loading);
}

async function loadStaticLogs(taskId) {
  stopSSE();
  const term = $("#log-terminal");
  if (!term) return;
  const reqId = (state.logCursor?.reqId || 0) + 1;
  state.logCursor = { file: state.selectedLogFile || "", nextBefore: 0, hasMore: false, loading: true, staticMode: true, reqId };
  syncOlderLogsButton();
  const params = new URLSearchParams({ limit: "200" });
  if (state.selectedLogFile) params.set("file", state.selectedLogFile);
  if (state.rawLogs) params.set("raw", "1");
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/logs?${params.toString()}`);
    if (!state.logCursor || state.logCursor.reqId !== reqId || state.drawerTaskId !== taskId) return;
    term.textContent = "";
    const lines = Array.isArray(data.lines) ? data.lines : [];
    if (!lines.length) {
      term.textContent = "该日志文件暂无内容。";
    } else {
      for (const txt of lines) term.appendChild(makeLogLineNode(txt));
    }
    state.logCursor = {
      file: data.file || state.selectedLogFile || "",
      nextBefore: Number(data.next_before || 0),
      hasMore: Boolean(data.has_more),
      loading: false,
      staticMode: true,
      reqId,
    };
    syncOlderLogsButton();
    if (state.autoScroll) term.scrollTop = term.scrollHeight;
  } catch (err) {
    if (!state.logCursor || state.logCursor.reqId !== reqId) return;
    state.logCursor.loading = false;
    state.logCursor.hasMore = false;
    syncOlderLogsButton();
    term.textContent = err && err.status === 404 ? "该任务暂无可读取的日志文件。" : `加载日志失败：${err?.message || "未知错误"}`;
  }
}

async function loadOlderLogs(taskId) {
  const term = $("#log-terminal");
  const cursor = state.logCursor;
  if (!term || !cursor || !cursor.hasMore || cursor.loading) return;
  const reqId = cursor.reqId;
  cursor.loading = true;
  syncOlderLogsButton();
  const params = new URLSearchParams({ limit: "200", before: String(cursor.nextBefore) });
  const targetFile = cursor.file || state.selectedLogFile;
  if (targetFile) params.set("file", targetFile);
  if (state.rawLogs) params.set("raw", "1");
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/logs?${params.toString()}`);
    if (!state.logCursor || state.logCursor.reqId !== reqId || state.drawerTaskId !== taskId) return;
    const lines = Array.isArray(data.lines) ? data.lines : [];
    const prevHeight = Number(term.scrollHeight || 0);
    const prevTop = Number(term.scrollTop || 0);
    const anchor = term.firstChild || null;
    for (const txt of lines) {
      const node = makeLogLineNode(txt);
      if (typeof term.insertBefore === "function") term.insertBefore(node, anchor);
      else term.appendChild(node);
    }
    const nextHeight = Number(term.scrollHeight || 0);
    term.scrollTop = prevTop + Math.max(0, nextHeight - prevHeight);
    state.logCursor.nextBefore = Number(data.next_before || 0);
    state.logCursor.hasMore = Boolean(data.has_more);
    state.logCursor.loading = false;
    syncOlderLogsButton();
  } catch (err) {
    if (state.logCursor && state.logCursor.reqId === reqId) {
      state.logCursor.loading = false;
      syncOlderLogsButton();
    }
    if (typeof toast === "function") toast("加载更早日志失败：" + (err?.message || ""), "error");
  }
}

function connectLogSSE(taskId) {
  stopSSE();
  const term = $("#log-terminal");
  if (!term) return;
  term.textContent = "";
  const reqId = (state.logCursor?.reqId || 0) + 1;
  state.logCursor = { file: state.selectedLogFile || "", nextBefore: 0, hasMore: false, loading: false, staticMode: false, reqId };
  syncOlderLogsButton();
  const params = new URLSearchParams();
  if (state.selectedLogFile) params.set("file", state.selectedLogFile);
  if (state.rawLogs) params.set("raw", "1");
  const url = `/api/tasks/${encodeURIComponent(taskId)}/logs/stream?${params.toString()}`;
  const es = new EventSource(url);
  state.sse = es;
  if (typeof es.addEventListener === "function") {
    es.addEventListener("meta", (ev) => {
      if (state.sse !== es) return;
      let meta = {};
      try { meta = JSON.parse(ev.data || "{}"); } catch { meta = {}; }
      if (meta.reset) term.textContent = "";
      if (state.logCursor && state.logCursor.reqId === reqId) {
        if (meta.file) state.logCursor.file = meta.file;
        if (meta.next_before !== undefined) state.logCursor.nextBefore = Number(meta.next_before || 0);
        if (meta.has_more !== undefined) state.logCursor.hasMore = Boolean(meta.has_more);
        syncOlderLogsButton();
      }
    });
    es.addEventListener("eof", () => {
      if (state.sse === es) stopSSE();
    });
  }
  es.onmessage = (ev) => {
    if (state.sse !== es) return;
    term.appendChild(makeLogLineNode(ev.data || ""));
    if (term.childNodes && term.childNodes.length > 1500) term.removeChild(term.firstChild);
    if (state.autoScroll) term.scrollTop = term.scrollHeight;
  };
  es.onerror = () => {
    if (!term.textContent) term.textContent = "该任务暂无可流式读取的实时日志。";
  };
}

/* ==================== TAB 2: PROJECTS ==================== */
async function renderProjects(container) {
  const [projects, workflows] = await Promise.all([
    api("/api/projects"),
    api("/api/workflows").catch(() => state.workflows || []),
  ]);
  state.projects = projects;
  if (Array.isArray(workflows) && workflows.length) state.workflows = workflows;
  container.innerHTML = `
    <div class="toolbar">
      <div class="muted">共托管 ${projects.length} 个项目，保存后立即热重载，4 个 Bot 同步生效。</div>
      <div class="toolbar-group">
        <button id="btn-sync-all-issues" class="btn">同步全部项目 Issues</button>
        <button id="btn-add-project" class="btn btn-primary">+ 添加新项目</button>
      </div>
    </div>
    <div class="grid">
      ${projects.map((p) => `
        <div class="card card-stack">
          <div class="card-body">
            <div class="task-top">
              <h3>${esc(p.label)} <span class="muted small">(${esc(p.id)})</span></h3>
              <span class="badge ${p.mirror_status === "ready" ? "badge-ok" : "badge-warn"}">${p.mirror_status === "ready" ? "镜像就绪" : "未拉取"}</span>
            </div>
            <div class="muted small">${esc(p.repository)} · 分支 ${esc(p.default_branch)}</div>
            <p style="margin:8px 0">${esc(p.description || "暂无简介")}</p>
            <div class="small"><strong>技术栈：</strong>${esc(p.stack || "-")}</div>
            <div class="small"><strong>别名：</strong>${esc((p.aliases || []).join(", ") || "-")}</div>
            <div class="small"><strong>测试：</strong><code>${esc((p.test_commands || []).map((c) => c.join(" ")).join(" && ") || "未配置")}</code></div>
            ${(p.setup_commands || []).length ? `<div class="small"><strong>初始化：</strong><code>${esc(p.setup_commands.map((c) => c.join(" ")).join(" · "))}</code></div>` : ""}
            ${(p.shared_links || []).length ? `<div class="small"><strong>共享软链：</strong><code>${esc(p.shared_links.map((x) => `${x.source} → ${x.target}`).join(" · "))}</code></div>` : ""}
            ${(p.sensitive_paths || []).length ? `<div class="small"><strong>敏感路径：</strong><code>${esc(p.sensitive_paths.join(" · "))}</code></div>` : ""}
            ${Number(p.max_dev_concurrency || 0) > 0 ? `<div class="small"><strong>开发并发上限：</strong><code>${Number(p.max_dev_concurrency)}</code></div>` : ""}
            <div class="small"><strong>默认工作流：</strong>${esc(p.default_workflow || "standard_delivery")} ${workflowExecBadge(p.workflow_execution_status || ((p.default_workflow || "standard_delivery") === "standard_delivery" ? "executable" : "restricted"), p.workflow_execution_label)}</div>
            ${(() => {
              const rel = p.release && typeof p.release === "object" ? p.release : null;
              const recipes = rel && rel.recipes && typeof rel.recipes === "object" ? rel.recipes : null;
              if (p.has_explicit_release && recipes && Object.keys(recipes).length) {
                const items = Object.entries(recipes).map(([name, r]) => {
                  const isDef = name === rel.default;
                  const rtype = (r && r.type) || "none";
                  const irrev = r && r.irreversible ? " · 不可撤回" : "";
                  return `<span class="badge release-pill mono" title="${esc((r && r.description) || "")}">${esc(name)}${isDef ? "*" : ""} (${esc(rtype)}${esc(irrev)})</span>`;
                }).join(" ");
                return `<div class="small release-recipes-list"><strong>发布方案：</strong>${items}</div>`;
              }
              return `<div class="small"><strong>发布：</strong>${esc((p.deploy || {}).type || "none")}</div>`;
            })()}
            ${(() => {
              const gi = p.github_issues || {};
              if (!gi.enabled) {
                return `<div class="small muted"><strong>Issues 同步：</strong>未开启</div>`;
              }
              const triggers = [];
              if (Array.isArray(gi.labels) && gi.labels.length) triggers.push(`标签: ${gi.labels.join(", ")}`);
              if (gi.title_prefix) triggers.push(`前缀: ${gi.title_prefix}`);
              const lastSync = p.last_issue_sync;
              const lastHint = lastSync?.error
                ? ` · 上次失败: ${lastSync.error}`
                : (lastSync?.synced_at ? ` · 最近同步: ${fmtTime(lastSync.synced_at)}` : "");
              const resyncCount = Number(p.resyncable_issue_count || 0);
              const resyncHint = resyncCount > 0 ? ` · <span class="badge badge-warn">可重同步 ${resyncCount} 条</span>` : "";
              return `<div class="small issue-sync-summary"><strong>Issues 同步：</strong><span class="badge badge-ok">已开启</span> <code>${esc(triggers.join(" / ") || "-")}</code> · 已同步 ${Number(p.synced_issue_count || 0)} 条${resyncHint}${esc(lastHint)}</div>`;
            })()}
          </div>
          <div class="card-actions">
            <button class="btn btn-sm" data-sync="${esc(p.id)}">同步镜像</button>
            ${p.github_issues?.enabled ? `<button class="btn btn-sm" data-sync-issues="${esc(p.id)}">同步 Issues</button>` : ""}
            ${p.github_issues?.enabled && Number(p.resyncable_issue_count || 0) > 0 ? `<button class="btn btn-sm btn-primary" data-resync-issues="${esc(p.id)}" data-resync-count="${Number(p.resyncable_issue_count || 0)}">重新同步失败/取消 (${Number(p.resyncable_issue_count || 0)})</button>` : ""}
            <button class="btn btn-sm" data-test-check="${esc(p.id)}">预检测试</button>
            <button class="btn btn-sm" data-edit="${esc(p.id)}">编辑</button>
            <button class="btn btn-sm btn-danger" data-del="${esc(p.id)}">删除</button>
          </div>
        </div>
      `).join("")}
    </div>
  `;

  $("#btn-add-project").onclick = () => openProjectModal(null);
  const syncAllBtn = $("#btn-sync-all-issues");
  if (syncAllBtn) {
    syncAllBtn.onclick = () => withBusy(syncAllBtn, async () => {
      try {
        const res = await api("/api/issues/sync", {
          method: "POST",
          body: JSON.stringify({ resync_terminated: false }),
        });
        const list = Array.isArray(res?.projects) ? res.projects : [];
        const rows = list.length ? list.map((item) => `
          <tr>
            <td><strong>${esc(item.project_id || "-")}</strong></td>
            <td class="mono">${Number(item.scanned || 0)}</td>
            <td class="mono">${Number(item.matched || 0)}</td>
            <td class="mono">${Number(item.created || 0)}</td>
            <td class="mono">${Number(item.skipped_existing || 0)}</td>
            <td>${item.error ? `<span class="small" style="color:var(--danger)">${esc(item.error)}</span>` : `<span class="badge" data-tone="ok">正常</span>`}</td>
          </tr>
        `).join("") : `<tr><td colspan="6" class="muted">当前没有开启 GitHub Issues 同步的项目</td></tr>`;
        openModal("全部项目 Issues 同步结果", `
          <div class="small" style="margin-bottom:10px">
            共扫描 <strong>${Number(res?.scanned || 0)}</strong> 条，命中 <strong>${Number(res?.matched || 0)}</strong> 条，新建 <strong>${Number(res?.created || 0)}</strong> 个任务（已跳过已有 ${Number(res?.skipped_existing || 0)} 条，过滤 ${Number(res?.skipped_filtered || 0)} 条）。
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>项目</th><th>扫描</th><th>命中</th><th>新建</th><th>已存在跳过</th><th>状态</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        `);
        toast(`全部项目 Issues 同步完成：新建 ${Number(res?.created || 0)} 个任务`);
        render();
      } catch (err) {
        toast("全部项目 Issues 同步失败：" + err.message, "error");
      }
    });
  }
  $$('[data-sync]').forEach((btn) => {
    btn.onclick = () => withBusy(btn, async () => {
      try {
        await api(`/api/projects/${encodeURIComponent(btn.dataset.sync)}/sync`, { method: "POST" });
        toast(`已同步镜像 ${btn.dataset.sync}`);
        render();
      } catch (err) {
        toast("同步失败：" + err.message, "error");
      }
    });
  });
  $$("[data-sync-issues]").forEach((btn) => {
    btn.onclick = () => withBusy(btn, async () => {
      const pid = btn.dataset.syncIssues;
      try {
        const res = await api(`/api/projects/${encodeURIComponent(pid)}/sync-issues`, { method: "POST", body: JSON.stringify({}) });
        toast(`Issues 同步完成（${pid}）：扫描 ${Number(res.scanned || 0)} 条，命中 ${Number(res.matched || 0)} 条，新建 ${Number(res.created || 0)} 个任务`);
        render();
      } catch (err) {
        toast("Issues 同步失败：" + err.message, "error");
      }
    });
  });
  $$("[data-resync-issues]").forEach((btn) => {
    btn.onclick = async () => {
      const pid = btn.dataset.resyncIssues;
      const count = Number(btn.dataset.resyncCount || 0);
      if (!(await confirmDialog(`确定为项目 ${pid} 重新同步已取消/失败的 Open Issues（当前可重同步 ${count} 条）？`))) return;
      return withBusy(btn, async () => {
        try {
          const res = await api(`/api/projects/${encodeURIComponent(pid)}/sync-issues`, {
            method: "POST",
            body: JSON.stringify({ resync_terminated: true }),
          });
          toast(`Issues 重同步完成（${pid}）：新建 ${Number(res.created || 0)} 个任务（含重同步 ${Number(res.resynced || 0)} 条）`);
          render();
        } catch (err) {
          toast("Issues 重同步失败：" + err.message, "error");
        }
      });
    };
  });
  $$("[data-test-check]").forEach((btn) => {
    btn.onclick = () => withBusy(btn, async () => {
      const pid = btn.dataset.testCheck;
      try {
        const result = await api(`/api/projects/${encodeURIComponent(pid)}/test-check`, { method: "POST" });
        openModal(`${result.passed ? "OK" : "错误"} ${pid} 预检结果`, `
          <div class="badge ${result.passed ? "badge-ok" : "badge-danger"}">${result.passed ? "通过" : "失败"}</div>
          <p>${esc(result.summary || "")}</p>
          <pre class="plan-box" style="max-height:55vh;overflow:auto;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px">${esc(result.output || "（无输出）")}</pre>
        `);
      } catch (err) {
        openModal(`错误 ${pid} 预检失败`, `<div class="error-text">${esc(err.message)}</div>`);
      }
    });
  });
  $$("[data-edit]").forEach((btn) => {
    btn.onclick = () => {
      const proj = projects.find((x) => x.id === btn.dataset.edit);
      if (proj) openProjectModal(proj);
    };
  });
  $$("[data-del]").forEach((btn) => {
    btn.onclick = async () => {
      if (!(await confirmDialog(`确定从配置中移除项目 ${btn.dataset.del}？（不会删除磁盘镜像）`, { danger: true }))) return;
      return withBusy(btn, async () => {
        try {
          await api(`/api/projects/${encodeURIComponent(btn.dataset.del)}`, { method: "DELETE" });
          toast(`已移除项目 ${btn.dataset.del}`);
          render();
        } catch (err) {
          toast("删除失败：" + err.message, "error");
        }
      });
    };
  });
}

function formatArgvLines(cmds) {
  if (!Array.isArray(cmds) || !cmds.length) return "";
  return cmds
    .filter((argv) => Array.isArray(argv) && argv.length > 0)
    .map((argv) => {
      const tokens = argv.map((x) => String(x));
      const simple =
        tokens.every((tok) => tok.length > 0 && !/[\s'"\\]/.test(tok)) &&
        !tokens[0].startsWith("[");
      return simple ? tokens.join(" ") : JSON.stringify(tokens);
    })
    .join("\n");
}

function parseArgvLines(text, fieldLabel = "命令") {
  const lines = String(text ?? "").split(/\r?\n/);
  const result = [];
  for (let i = 0; i < lines.length; i += 1) {
    const lineNo = i + 1;
    const trimmed = lines[i].trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("[")) {
      let parsed;
      try {
        parsed = JSON.parse(trimmed);
      } catch {
        throw new Error(`${fieldLabel}第 ${lineNo} 行 JSON 数组语法无效`);
      }
      if (!Array.isArray(parsed) || parsed.length === 0 || !parsed.every((x) => typeof x === "string")) {
        throw new Error(`${fieldLabel}第 ${lineNo} 行必须是非空字符串数组（例如 ["pytest", "-k", "not slow"]）`);
      }
      result.push(parsed);
    } else {
      if (/['"\\]/.test(trimmed)) {
        throw new Error(`${fieldLabel}第 ${lineNo} 行含引号或反斜杠，请改用 JSON 数组写法（例如 ["pytest", "-k", "not slow"]）`);
      }
      result.push(trimmed.split(/\s+/).filter(Boolean));
    }
  }
  return result;
}

function hasReleaseDesignBlockers(findings) {
  return Array.isArray(findings) && findings.some((f) => f && f.severity === "blocker");
}

function canApplyReleaseDraft(draftState) {
  if (!draftState || !draftState.draft || typeof draftState.draft !== "object") return false;
  return !hasReleaseDesignBlockers(draftState.findings);
}

function stableReleaseJson(value) {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return "[" + value.map((item) => stableReleaseJson(item)).join(",") + "]";
  const keys = Object.keys(value).sort();
  return "{" + keys.map((k) => JSON.stringify(k) + ":" + stableReleaseJson(value[k])).join(",") + "}";
}

function hasUnsavedReleaseTextareaChanges(currentText, serverRelease, hasExplicitRelease) {
  const trimmed = String(currentText || "").trim();
  const baselineObj = hasExplicitRelease && serverRelease && typeof serverRelease === "object" ? serverRelease : null;
  if (!trimmed) return Boolean(baselineObj);
  if (!baselineObj) return true;
  try {
    const parsed = JSON.parse(trimmed);
    return stableReleaseJson(parsed) !== stableReleaseJson(baselineObj);
  } catch {
    return true;
  }
}

function formatReleaseHighlightValue(val) {
  if (val === null || val === undefined) return "-";
  if (typeof val === "boolean" || typeof val === "number") return String(val);
  if (typeof val === "string") return val;
  if (Array.isArray(val) && val.every((x) => Array.isArray(x))) {
    return val.map((cmd) => cmd.join(" ")).join("; ");
  }
  if (Array.isArray(val) && val.every((x) => typeof x === "string")) {
    return val.join(" ");
  }
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function renderReleaseDesignResult(draftState) {
  if (!draftState || !draftState.hasResult) return "";
  const findings = Array.isArray(draftState.findings) ? draftState.findings : [];
  const questions = Array.isArray(draftState.questions) ? draftState.questions : [];
  const diff = draftState.diff && typeof draftState.diff === "object" ? draftState.diff : null;
  const parts = [];

  if (questions.length) {
    parts.push(`
      <div class="rd-section rd-questions">
        <div class="rd-section-title">需要确认的问题</div>
        <ul class="rd-list">${questions.map((q) => `<li>${esc(q)}</li>`).join("")}</ul>
      </div>
    `);
  }

  if (findings.length) {
    const severityMeta = {
      blocker: ["阻断", "danger"],
      warning: ["警告", "signal"],
      info: ["提示", "idle"],
    };
    parts.push(`
      <div class="rd-section rd-findings">
        <div class="rd-section-title">确定性安全校验</div>
        <div class="rd-finding-list">
          ${findings.map((f) => {
            const sev = String(f?.severity || "info");
            const [label, tone] = severityMeta[sev] || [sev, "idle"];
            const recipeTag = f?.recipe ? `<code class="rd-recipe-tag">${esc(f.recipe)}</code>` : "";
            return `<div class="rd-finding-item" data-severity="${esc(sev)}"><span class="badge" data-tone="${tone}">${esc(label)}</span>${recipeTag}<span>${esc(f?.message || "")}</span></div>`;
          }).join("")}
        </div>
      </div>
    `);
  }

  if (draftState.draft && diff) {
    const added = Array.isArray(diff.added) ? diff.added : [];
    const modified = Array.isArray(diff.modified) ? diff.modified : [];
    const removed = Array.isArray(diff.removed) ? diff.removed : [];
    const highlights = Array.isArray(diff.highlights) ? diff.highlights : [];
    const changeBadges = [
      ...added.map((n) => `<span class="badge" data-tone="ok">新增 ${esc(n)}</span>`),
      ...modified.map((n) => `<span class="badge" data-tone="signal">修改 ${esc(n)}</span>`),
      ...removed.map((n) => `<span class="badge" data-tone="danger">删除 ${esc(n)}</span>`),
    ];
    if (diff.default_changed) {
      changeBadges.push(`<span class="badge" data-tone="signal">默认方案: ${esc(diff.default_changed.before || "无")} -&gt; ${esc(diff.default_changed.after || "")}</span>`);
    }
    const highlightLabels = {
      commands: "命令",
      build_cmd: "构建命令",
      smoke_cmd: "冒烟命令",
      reload_when_idle_cmd: "空闲重载命令",
      health_checks: "健康检查",
      ssh_host: "主机",
      remote_bin: "远端路径",
      workflow: "Workflow",
      irreversible: "不可撤回",
    };
    const highlightHtml = highlights.length
      ? `<div class="rd-highlights">${highlights.map((h) => {
          const fld = String(h?.field || "");
          const fldLabel = highlightLabels[fld] || fld;
          const tone = fld === "irreversible" && h?.after === true
            ? "danger"
            : (fld === "ssh_host" || fld === "commands" || fld === "build_cmd" || fld === "smoke_cmd" ? "signal" : "run");
          const valText = h?.after !== null && h?.after !== undefined
            ? formatReleaseHighlightValue(h.after)
            : formatReleaseHighlightValue(h?.before);
          return `<div class="rd-hl-row" data-field="${esc(fld)}"><span class="badge" data-tone="${tone}">${esc(fldLabel)}</span><code>${esc(h?.recipe || "")}.${esc(fld)}</code><span class="rd-hl-val mono">${esc(valText)}</span></div>`;
        }).join("")}</div>`
      : "";
    const unified = String(diff.unified_diff || "");
    const diffLinesHtml = unified
      ? `<pre class="rd-diff-pre mono">${unified.split("\n").map((line) => {
          const cls = line.startsWith("+") && !line.startsWith("+++")
            ? "rd-diff-add"
            : (line.startsWith("-") && !line.startsWith("---") ? "rd-diff-del" : (line.startsWith("@@") ? "rd-diff-hunk" : ""));
          return `<span class="rd-diff-line ${cls}">${esc(line)}</span>`;
        }).join("\n")}</pre>`
      : `<div class="small muted">草案与当前配置无 JSON 差异</div>`;

    parts.push(`
      <div class="rd-section rd-diff">
        <div class="rd-section-title">差异预览</div>
        <div class="rd-change-badges">${changeBadges.length ? changeBadges.join(" ") : `<span class="muted small">无方案增删改</span>`}</div>
        ${highlightHtml}
        ${diffLinesHtml}
      </div>
    `);
  } else if (!questions.length && !findings.length) {
    parts.push(`<div class="small muted">未生成有效草案，请补充更详细的自然语言说明后重试。</div>`);
  }

  return parts.join("");
}

async function applyReleaseDraftToForm({ draftState, textarea, serverRelease, hasExplicitRelease, confirmFn, onApplied }) {
  if (!canApplyReleaseDraft(draftState)) return false;
  if (hasUnsavedReleaseTextareaChanges(textarea?.value || "", serverRelease, hasExplicitRelease)) {
    const confirmed = await confirmFn("当前发布方案文本框存在未保存的手动改动，应用草案将覆盖文本框内容，是否继续？", { danger: false });
    if (!confirmed) return false;
  }
  if (textarea) {
    textarea.value = JSON.stringify(draftState.draft, null, 2);
  }
  if (typeof onApplied === "function") onApplied();
  return true;
}

function openProjectModal(proj) {
  const isEdit = Boolean(proj);
  const p = proj || { id: "", label: "", repository: "", default_branch: "main", default_workflow: "standard_delivery", aliases: [], stack: "", description: "", test_commands: [], setup_commands: [], shared_links: [], sensitive_paths: [], max_dev_concurrency: 0, deploy: { type: "none" } };
  const curWf = String(p.default_workflow || "standard_delivery").trim() || "standard_delivery";
  const knownWorkflows = (typeof state !== "undefined" && state && Array.isArray(state.workflows) && state.workflows.length)
    ? state.workflows
    : [
      { id: "standard_delivery", name: "Standard delivery", execution_status: "executable", execution_label: "当前执行链路" },
      { id: "quick_fix", name: "Quick fix", execution_status: "restricted", execution_label: "规划/受限（未接入自动交付）" },
      { id: "readonly_audit", name: "Read-only audit", execution_status: "restricted", execution_label: "规划/受限（未接入自动交付）" },
    ];
  const wfOptionsList = [...knownWorkflows];
  if (!wfOptionsList.some((w) => w.id === curWf)) {
    wfOptionsList.push({ id: curWf, name: curWf, execution_status: "unknown", execution_label: "未知工作流（未接入自动交付）" });
  }
  const wfSelectOptions = wfOptionsList.map((w) => {
    const status = w.execution_status || (w.id === "standard_delivery" ? "executable" : "restricted");
    const label = w.execution_label || (status === "executable" ? "当前执行链路" : "规划/受限（未接入自动交付）");
    return `<option value="${esc(w.id)}" ${w.id === curWf ? "selected" : ""}>${esc(w.name || w.id)} (${esc(w.id)}) — ${esc(label)}</option>`;
  }).join("");
  const curWfExec = curWf === "standard_delivery";
  const gi = p.github_issues || {
    enabled: false,
    labels: ["devflow"],
    title_prefix: "[devflow]",
    ignore_labels: ["wontfix", "duplicate", "invalid", "hold"],
    allowed_authors: [],
    poll_interval_sec: 300,
    require_approval: true,
    auto_close: true,
    comment_on_issue: true,
  };
  openModal(isEdit ? `编辑项目：${p.id}` : "添加新项目（支持自动探测）", `
    <form id="proj-form">
      <div class="field">
        <label>GitHub 仓库（owner/repo 或完整 URL）</label>
        <div class="input-action-row">
          <input name="repository" value="${esc(p.repository)}" placeholder="https://github.com/owner/repo" required>
          <button type="button" id="btn-probe" class="btn">自动探测</button>
        </div>
      </div>
      <div class="field-row">
        <div class="field"><label>项目 ID（小写字母/数字/-/_）</label><input name="id" value="${esc(p.id)}" ${isEdit ? "readonly" : ""} required></div>
        <div class="field"><label>显示名称</label><input name="label" value="${esc(p.label)}" required></div>
      </div>
      <div class="field">
        <label>默认工作流</label>
        <select name="default_workflow">${wfSelectOptions}</select>
        <div id="proj-wf-warning" class="wf-warn-banner small ${curWfExec ? "hidden" : ""}">注意：当前所选工作流属于「规划/受限（未接入自动交付）」，该项目的任务将在规划/交付前暂停，需切换为 <code>standard_delivery</code> 后才可执行自动交付。</div>
      </div>
      <div class="field-row">
        <div class="field"><label>默认分支</label><input name="default_branch" value="${esc(p.default_branch || "main")}"></div>
        <div class="field"><label>触发别名（逗号分隔）</label><input name="aliases" value="${esc((p.aliases || []).join(", "))}"></div>
      </div>
      <div class="field"><label>技术栈</label><input name="stack" value="${esc(p.stack || "")}"></div>
      <div class="field"><label>项目说明</label><input name="description" value="${esc(p.description || "")}"></div>
      <div class="field"><label>测试命令（每行一条：简单命令用空格分隔，含空格/引号/空串参数请写单行 JSON 数组如 <code>["pytest","-k","not slow"]</code>）</label><textarea name="test_commands" rows="3" class="mono">${esc(formatArgvLines(p.test_commands || []))}</textarea></div>
      <div class="field"><label>初始化命令（setup_commands，每行一条：空格分隔或单行 JSON 数组）</label><textarea name="setup_commands" rows="3" class="mono">${esc(formatArgvLines(p.setup_commands || []))}</textarea></div>
      <div class="field"><label>共享软链（shared_links，JSON 数组）</label><textarea name="shared_links" rows="3">${esc(JSON.stringify(p.shared_links || [], null, 2))}</textarea></div>
      <div class="field"><label>敏感路径（sensitive_paths，每行一条 glob，命中自动升 L）</label><textarea name="sensitive_paths" rows="3" placeholder="例如：auth/*">${esc((p.sensitive_paths || []).join("\n"))}</textarea></div>
      <div class="field"><label>同项目开发并发上限（max_dev_concurrency，0 表示不限制，设为 1 可串行开发防热点文件冲突）</label><input type="number" min="0" step="1" name="max_dev_concurrency" value="${Number(p.max_dev_concurrency || 0)}"></div>
      <div class="field">
        <div class="rd-field-head">
          <label>发布方案配置（release JSON，优先于下方旧 deploy；留空则沿用旧 deploy 或保留既有 recipes）</label>
          <div class="toolbar-group">
            ${isEdit && p.has_explicit_release ? `<button type="button" id="btn-clear-release" class="btn btn-sm btn-danger">切换回旧版部署配置</button>` : ""}
            ${isEdit ? `<button type="button" id="btn-toggle-release-designer" class="btn btn-sm">用自然语言生成</button>` : `<span class="small muted">保存项目后可用自然语言起草</span>`}
          </div>
        </div>
        <div id="clear-release-hint" class="small error-text hidden">已标记切换回旧版部署配置，保存后将移除 release.recipes 并按下方 deploy 配置生效。</div>
        <textarea name="release" rows="6" placeholder='{"default":"merge_only","recipes":{"merge_only":{"type":"none","description":"只合并代码"}}}' class="mono">${esc(p.has_explicit_release && p.release ? JSON.stringify(p.release, null, 2) : "")}</textarea>
        ${isEdit ? `
        <div id="release-designer-panel" class="rd-panel hidden">
          <div class="rd-panel-head">
            <span class="form-section-title" style="margin:0">自然语言起草发布方案（只读分析仓库与 Workflow）</span>
          </div>
          <textarea id="release-design-input" rows="3" placeholder="例如：新增一个 github_workflow 方案调用 release.yml 发版，或修改 prod 方案的描述；仅改动提及的方案"></textarea>
          <div class="toolbar-group rd-actions">
            <button type="button" id="btn-release-draft-gen" class="btn btn-sm btn-primary">生成草案</button>
            <button type="button" id="btn-release-draft-apply" class="btn btn-sm" disabled>应用到发布配置</button>
            <button type="button" id="btn-release-draft-discard" class="btn btn-sm" disabled>放弃草案</button>
          </div>
          <div id="release-design-save-guard" class="small error-text hidden">当前草案存在阻断项（blocker），请修正重新生成或先点击「放弃草案」后再保存项目。</div>
          <div id="release-design-result" class="rd-result"></div>
        </div>
        ` : ""}
      </div>
      <div class="field"><label>旧版发布配置（deploy JSON，仅在未配置 release 时生效）</label><textarea name="deploy" rows="3">${esc(JSON.stringify(p.deploy || { type: "none" }, null, 2))}</textarea></div>
      <div class="issue-sync-box">
        <div class="form-section-title">GitHub Issues 自动同步</div>
        <label class="checkbox-row"><input type="checkbox" name="gi_enabled" ${gi.enabled ? "checked" : ""}><span>开启 GitHub Issues 自动同步（仅同步命中下方触发标识的 Open Issues）</span></label>
        <div class="field-row">
          <div class="field"><label>触发标签白名单（逗号分隔）</label><input name="gi_labels" value="${esc((gi.labels || []).join(", "))}" placeholder="devflow"></div>
          <div class="field"><label>标题触发前缀（留空则仅认标签）</label><input name="gi_title_prefix" value="${esc(gi.title_prefix ?? "[devflow]")}" placeholder="[devflow]"></div>
        </div>
        <div class="field-row">
          <div class="field"><label>排除标签黑名单（逗号分隔）</label><input name="gi_ignore_labels" value="${esc((gi.ignore_labels || []).join(", "))}" placeholder="wontfix, duplicate, invalid, hold"></div>
          <div class="field"><label>轮询间隔（秒，最小 30）</label><input type="number" min="30" name="gi_poll_interval_sec" value="${Number(gi.poll_interval_sec || 300)}"></div>
        </div>
        <div class="field"><label>允许作者白名单（逗号分隔；留空时打标放行，纯标题前缀仅放行仓库 Owner）</label><input name="gi_allowed_authors" value="${esc((gi.allowed_authors || []).join(", "))}" placeholder="留空默认安全模式"></div>
        <div class="field-row">
          <label class="checkbox-row"><input type="checkbox" name="gi_require_approval" ${gi.require_approval !== false ? "checked" : ""}><span>同步任务强制等待人工确认（AWAITING_GO）</span></label>
          <label class="checkbox-row"><input type="checkbox" name="gi_auto_close" ${gi.auto_close !== false ? "checked" : ""}><span>PR 合并后自动关闭关联 Issue（Closes #N）</span></label>
        </div>
        <label class="checkbox-row"><input type="checkbox" name="gi_comment_on_issue" ${gi.comment_on_issue !== false ? "checked" : ""}><span>在 GitHub Issue 下自动回帖同步任务进展（不泄露局域网 IP 与本地路径）</span></label>
      </div>
      <div class="toolbar-group" style="justify-content:flex-end">
        <button type="button" class="btn" id="proj-cancel">取消</button>
        <button type="submit" class="btn btn-primary">保存并热生效</button>
      </div>
    </form>
  `, (root) => {
    const form = root.querySelector("#proj-form");
    const submitBtn = form.querySelector("[type=submit]");
    root.querySelector("#proj-cancel").onclick = closeModal;
    const wfSelect = form.default_workflow;
    const wfWarn = root.querySelector("#proj-wf-warning");
    if (wfSelect && wfWarn) {
      wfSelect.onchange = () => {
        wfWarn.classList.toggle("hidden", (wfSelect.value || "").trim() === "standard_delivery");
      };
    }

    const draftState = {
      hasResult: false,
      draft: null,
      diff: null,
      findings: [],
      questions: [],
      base_hash: "",
    };
    let clearRelease = false;

    const designerToggle = root.querySelector("#btn-toggle-release-designer");
    const designerPanel = root.querySelector("#release-designer-panel");
    const designInput = root.querySelector("#release-design-input");
    const genBtn = root.querySelector("#btn-release-draft-gen");
    const applyBtn = root.querySelector("#btn-release-draft-apply");
    const discardBtn = root.querySelector("#btn-release-draft-discard");
    const resultEl = root.querySelector("#release-design-result");
    const saveGuardEl = root.querySelector("#release-design-save-guard");
    const clearReleaseBtn = root.querySelector("#btn-clear-release");
    const clearReleaseHint = root.querySelector("#clear-release-hint");

    const setClearReleaseState = (next) => {
      clearRelease = Boolean(next);
      if (clearReleaseHint && clearReleaseHint.classList) {
        clearReleaseHint.classList.toggle("hidden", !clearRelease);
      }
    };

    if (form.release) {
      form.release.oninput = () => {
        if ((form.release.value || "").trim()) setClearReleaseState(false);
      };
    }

    if (clearReleaseBtn) {
      clearReleaseBtn.onclick = async () => {
        const confirmed = await confirmDialog("确定切换回旧版部署配置（deploy）？保存后将移除当前的 release.recipes 配置。", { danger: true });
        if (!confirmed) return;
        if (form.release) form.release.value = "";
        setClearReleaseState(true);
        draftState.hasResult = false;
        draftState.draft = null;
        draftState.diff = null;
        draftState.findings = [];
        draftState.questions = [];
        draftState.base_hash = "";
        syncReleaseDesignerUi();
        toast("已清空发布方案，请核对下方 deploy JSON 后点击保存");
      };
    }

    const syncReleaseDesignerUi = () => {
      if (!designerPanel) return;
      const blocked = hasReleaseDesignBlockers(draftState.findings);
      if (applyBtn) applyBtn.disabled = !canApplyReleaseDraft(draftState);
      if (discardBtn) discardBtn.disabled = !draftState.hasResult;
      if (submitBtn) submitBtn.disabled = blocked;
      if (saveGuardEl) saveGuardEl.classList.toggle("hidden", !blocked);
      if (genBtn && !genBtn.hasAttribute("aria-busy")) {
        genBtn.textContent = draftState.draft ? "补充说明并重新生成" : "生成草案";
      }
      if (resultEl) {
        resultEl.innerHTML = renderReleaseDesignResult(draftState);
      }
    };

    if (designerToggle && designerPanel) {
      designerToggle.onclick = () => {
        const isHidden = designerPanel.classList.toggle("hidden");
        designerToggle.textContent = isHidden ? "用自然语言生成" : "收起起草面板";
        if (!isHidden && designInput) designInput.focus();
      };
    }

    if (genBtn && designInput) {
      genBtn.onclick = () => withBusy(genBtn, async () => {
        const text = designInput.value.trim();
        if (!text) return toast("请输入发布方案的自然语言说明", "error");
        try {
          const payload = { text };
          if (draftState.draft && typeof draftState.draft === "object") {
            payload.previous_draft = draftState.draft;
          }
          const res = await api(`/api/projects/${encodeURIComponent(p.id)}/release/draft`, {
            method: "POST",
            body: JSON.stringify(payload),
          });
          draftState.hasResult = true;
          draftState.draft = res.draft && typeof res.draft === "object" ? res.draft : null;
          draftState.diff = res.diff && typeof res.diff === "object" ? res.diff : null;
          draftState.findings = Array.isArray(res.findings) ? res.findings : [];
          draftState.questions = Array.isArray(res.questions) ? res.questions : [];
          draftState.base_hash = String(res.base_hash || "");
          syncReleaseDesignerUi();
          if (hasReleaseDesignBlockers(draftState.findings)) {
            toast("草案存在阻断项，请根据提示修正后重新生成", "error");
          } else if (!draftState.draft) {
            toast("需要补充信息，请查看下方问题后重新生成");
          } else {
            toast("发布方案草案已生成，请核对差异后点击应用");
          }
        } catch (err) {
          toast("生成草案失败：" + err.message, "error");
        }
      });
    }

    if (applyBtn) {
      applyBtn.onclick = async () => {
        const applied = await applyReleaseDraftToForm({
          draftState,
          textarea: form.release,
          serverRelease: p.release,
          hasExplicitRelease: Boolean(p.has_explicit_release),
          confirmFn: confirmDialog,
          onApplied: () => {
            setClearReleaseState(false);
            toast("已将草案填入发布方案文本框，请核对后点击「保存并热生效」");
          },
        });
        if (!applied && !canApplyReleaseDraft(draftState)) {
          toast("当前草案不可应用（存在阻断项或未生成有效草案）", "error");
        }
      };
    }

    if (discardBtn) {
      discardBtn.onclick = () => {
        draftState.hasResult = false;
        draftState.draft = null;
        draftState.diff = null;
        draftState.findings = [];
        draftState.questions = [];
        draftState.base_hash = "";
        syncReleaseDesignerUi();
        toast("已放弃当前发布方案草案");
      };
    }

    root.querySelector("#btn-probe").onclick = () => withBusy(root.querySelector("#btn-probe"), async () => {
      const repo = form.repository.value.trim();
      if (!repo) return toast("请先输入仓库地址");
      try {
        const res = await api("/api/projects/probe", { method: "POST", body: JSON.stringify({ repository: repo }) });
        if (!isEdit && res.id) form.id.value = res.id;
        if (res.label) form.label.value = res.label;
        if (res.repository) form.repository.value = res.repository;
        if (res.default_branch) form.default_branch.value = res.default_branch;
        if (res.aliases) form.aliases.value = res.aliases.join(", ");
        if (res.stack) form.stack.value = res.stack;
        if (res.description) form.description.value = res.description;
        if (res.test_commands) form.test_commands.value = formatArgvLines(res.test_commands);
        if (res.setup_commands) form.setup_commands.value = formatArgvLines(res.setup_commands);
        if (res.shared_links) form.shared_links.value = JSON.stringify(res.shared_links, null, 2);
        if (res.sensitive_paths) form.sensitive_paths.value = res.sensitive_paths.join("\n");
        if (res.max_dev_concurrency != null && form.max_dev_concurrency) form.max_dev_concurrency.value = String(res.max_dev_concurrency);
        toast("探测完成，请核对后保存");
      } catch (err) {
        toast("探测失败：" + err.message, "error");
      }
    });
    form.onsubmit = (e) => {
      e.preventDefault();
      if (hasReleaseDesignBlockers(draftState.findings)) {
        toast("当前发布草案存在阻断项，请修正重新生成或先放弃草案后再保存", "error");
        return;
      }
      const submit = form.querySelector("[type=submit]");
      return withBusy(submit, async () => {
        try {
          const testCommands = parseArgvLines(form.test_commands.value, "测试命令");
          const setupCommands = parseArgvLines(form.setup_commands.value, "初始化命令");
          const sharedLinks = JSON.parse(form.shared_links.value || '[]');
          const sensitivePaths = form.sensitive_paths.value.split("\n").map((l) => l.trim()).filter(Boolean);
          const rawDevConc = form.max_dev_concurrency?.value;
          const maxDevConcurrency = rawDevConc === undefined || String(rawDevConc).trim() === ""
            ? Number(p.max_dev_concurrency || 0)
            : Number.parseInt(String(rawDevConc).trim(), 10);
          if (!Number.isInteger(maxDevConcurrency) || maxDevConcurrency < 0) {
            toast("同项目开发并发上限必须为大于等于 0 的整数", "error");
            return;
          }
          const rawReleaseText = (form.release?.value || "").trim();
          const parsedRelease = rawReleaseText ? JSON.parse(rawReleaseText) : null;
          if (parsedRelease !== null) {
            if (!parsedRelease || typeof parsedRelease !== "object" || Array.isArray(parsedRelease) || !parsedRelease.recipes || typeof parsedRelease.recipes !== "object") {
              toast("release JSON 必须包含 default 与 recipes 对象", "error");
              return;
            }
            if (!parsedRelease.default || !Object.prototype.hasOwnProperty.call(parsedRelease.recipes, parsedRelease.default)) {
              toast("release.default 必须存在于 release.recipes 中", "error");
              return;
            }
          }
          let releaseDeployPart;
          if (parsedRelease) {
            releaseDeployPart = { release: parsedRelease };
          } else {
            const deploy = JSON.parse(form.deploy.value || '{"type":"none"}');
            releaseDeployPart = clearRelease ? { clear_release: true, deploy } : { deploy };
          }
          const giEnabled = Boolean(form.gi_enabled?.checked);
          const giLabels = (form.gi_labels?.value || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean);
          const giTitlePrefix = (form.gi_title_prefix?.value || "").trim();
          const giIgnoreLabels = (form.gi_ignore_labels?.value || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean);
          const giAllowedAuthors = (form.gi_allowed_authors?.value || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean);
          const giPollInterval = Math.max(30, Number(form.gi_poll_interval_sec?.value || 300) || 300);
          if (giEnabled && giLabels.length === 0 && !giTitlePrefix) {
            toast("开启 GitHub Issues 同步时，触发标签与标题前缀至少需填写一项", "error");
            return;
          }
          const payload = {
            id: form.id.value.trim(),
            label: form.label.value.trim(),
            repository: form.repository.value.trim(),
            default_branch: form.default_branch.value.trim() || "main",
            default_workflow: form.default_workflow.value.trim() || "standard_delivery",
            aliases: form.aliases.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
            stack: form.stack.value.trim(),
            description: form.description.value.trim(),
            test_commands: testCommands,
            setup_commands: setupCommands,
            shared_links: sharedLinks,
            sensitive_paths: sensitivePaths,
            max_dev_concurrency: maxDevConcurrency,
            ...releaseDeployPart,
            github_issues: {
              enabled: giEnabled,
              labels: giLabels,
              title_prefix: giTitlePrefix,
              ignore_labels: giIgnoreLabels,
              allowed_authors: giAllowedAuthors,
              poll_interval_sec: giPollInterval,
              require_approval: Boolean(form.gi_require_approval?.checked),
              auto_close: Boolean(form.gi_auto_close?.checked),
              comment_on_issue: Boolean(form.gi_comment_on_issue?.checked),
            },
          };
          if (isEdit) {
            await api(`/api/projects/${encodeURIComponent(p.id)}`, { method: "PUT", body: JSON.stringify(payload) });
          } else {
            await api("/api/projects", { method: "POST", body: JSON.stringify(payload) });
          }
          closeModal();
          toast("项目已保存并热生效");
          render();
        } catch (err) {
          toast("保存失败：" + err.message, "error");
        }
      });
    };
  });
}

/* ==================== TAB 3: MEMORY ==================== */
async function renderMemory(container) {
  const mem = await api("/api/memory");
  const projKeys = Object.keys(mem.projects || {});
  const roleKeys = Object.keys(mem.roles || {});
  if (state.memSub === "project" && !mem.projects[state.memKey]) state.memKey = projKeys[0] || "";
  if (state.memSub === "role" && !mem.roles[state.memKey]) state.memKey = roleKeys[0] || "supervisor";

  let editorHtml = "";
  if (state.memSub === "global") {
    editorHtml = `
      <div class="card">
        <h3>全局工程规范（4 个角色共享）</h3>
        <p class="muted small">最后更新：${esc(fmtTime(mem.global.updated_at))}</p>
        <textarea id="mem-text" class="memory-editor" placeholder="例如：默认使用中文注释、禁止泄露密钥、优先最小化改动…">${esc(mem.global.content || "")}</textarea>
        <div class="card-actions"><button id="btn-save-mem" class="btn btn-primary">保存 保存全局记忆</button></div>
      </div>
    `;
  } else if (state.memSub === "project") {
    const cur = mem.projects[state.memKey] || { content: "", repo_agents_md: null };
    editorHtml = `
      <div class="toolbar">
        <select id="mem-key-sel" style="width:auto">${projKeys.map((k) => `<option value="${esc(k)}" ${k === state.memKey ? "selected" : ""}>项目：${esc(k)}</option>`).join("")}</select>
      </div>
      <div class="memory-layout">
        <div class="card">
          <h3>DevFlow 项目补充记忆 (${esc(state.memKey)})</h3>
          <p class="muted small">最后更新：${esc(fmtTime(cur.updated_at))}</p>
          <textarea id="mem-text" class="memory-editor" placeholder="补充该项目专属约束、发布注意事项等…">${esc(cur.content || "")}</textarea>
          <div class="card-actions"><button id="btn-save-mem" class="btn btn-primary">保存 保存项目记忆</button></div>
        </div>
        <div class="card">
          <div class="md-card-head">
            <h3>仓库内 AGENTS.md（只读镜像视图）</h3>
            ${cur.repo_agents_md ? `<div class="toolbar-group"><button type="button" class="btn btn-sm" data-agents-md-mode="render" aria-pressed="${state.agentsMdRaw ? "false" : "true"}">渲染视图</button><button type="button" class="btn btn-sm" data-agents-md-mode="raw" aria-pressed="${state.agentsMdRaw ? "true" : "false"}">查看源码</button></div>` : ""}
          </div>
          ${cur.repo_agents_md ? (state.agentsMdRaw ? `<pre class="plan-box agents-md-view">${esc(cur.repo_agents_md)}</pre>` : `<div class="md-panel agents-md-view">${renderMarkdown(cur.repo_agents_md)}</div>`) : `<p class="muted small">该仓库镜像中未检测到 AGENTS.md</p>`}
        </div>
      </div>
    `;
  } else {
    const cur = mem.roles[state.memKey] || { content: "" };
    editorHtml = `
      <div class="toolbar">
        <select id="mem-key-sel" style="width:auto">${roleKeys.map((k) => `<option value="${esc(k)}" ${k === state.memKey ? "selected" : ""}>角色：${esc(k)}</option>`).join("")}</select>
      </div>
      <div class="card">
        <h3>角色专属记忆：${esc(state.memKey)}</h3>
        <p class="muted small">最后更新：${esc(fmtTime(cur.updated_at))}</p>
        <textarea id="mem-text" class="memory-editor" placeholder="例如：给 audit 写入专属 Review 清单，或给 supervisor 写入出方案习惯…">${esc(cur.content || "")}</textarea>
        <div class="card-actions"><button id="btn-save-mem" class="btn btn-primary">保存 保存角色记忆</button></div>
      </div>
    `;
  }

  container.innerHTML = `
    <div class="subtabs" style="padding:0 0 12px;border:none">
      <button data-msub="global" class="${state.memSub === "global" ? "active" : ""}">全局规范</button>
      <button data-msub="project" class="${state.memSub === "project" ? "active" : ""}">项目记忆 & AGENTS.md</button>
      <button data-msub="role" class="${state.memSub === "role" ? "active" : ""}">角色专属记忆</button>
    </div>
    ${editorHtml}
  `;

  $$("[data-msub]").forEach((b) => {
    b.onclick = () => {
      state.memSub = b.dataset.msub;
      render();
    };
  });
  const sel = $("#mem-key-sel");
  if (sel) {
    sel.onchange = (e) => {
      state.memKey = e.target.value;
      render();
    };
  }
  $$('[data-agents-md-mode]').forEach((button) => {
    button.onclick = () => {
      state.agentsMdRaw = button.dataset.agentsMdMode === "raw";
      render();
    };
  });
  const saveBtn = $("#btn-save-mem");
  if (saveBtn) {
    saveBtn.onclick = () => withBusy(saveBtn, async () => {
      try {
        await api("/api/memory", {
          method: "PUT",
          body: JSON.stringify({
            scope: state.memSub,
            key: state.memSub === "global" ? null : state.memKey,
            content: $("#mem-text").value,
          }),
        });
        toast("记忆已保存，下次调用自动注入");
        render();
      } catch (err) {
        toast("保存失败：" + err.message);
      }
    });
  }
}

/* ==================== TAB 4: SCHEDULES ==================== */
async function renderSchedules(container) {
  const [schedules, runs, projects, meta] = await Promise.all([
    api("/api/schedules"),
    api("/api/schedules/runs"),
    api("/api/projects"),
    api("/api/schedules/meta").catch(() => ({})),
  ]);
  state.projects = projects;
  state.scheduleMeta = meta && typeof meta === "object" ? meta : {};
  const tzLabel = state.scheduleMeta.timezone_label || state.scheduleMeta.timezone || "宿主机本地时区";
  const requireApproval = state.scheduleMeta.require_plan_approval !== false;
  const approvalNote = requireApproval
    ? "task 模式默认进入 AWAITING_GO 审批闸门"
    : "task 模式规划完成后将自动进入开发（当前未开启审批闸门）";
  const runDurationText = (r) => {
    if (!r || !r.started_at || !r.finished_at) return "—";
    const startMs = Date.parse(r.started_at);
    const endMs = Date.parse(r.finished_at);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs < startMs) return "—";
    return fmtDuration((endMs - startMs) / 1000);
  };

  container.innerHTML = `
    <div class="toolbar">
      <div class="muted" id="schedule-runtime-note">Cron 按宿主机本地时间（${esc(tzLabel)}）触发，inspect 模式只读巡检推飞书，${esc(approvalNote)}。</div>
      <button id="btn-add-sched" class="btn btn-primary">+ 新建定时任务</button>
    </div>
    <div class="grid" style="margin-bottom:20px">
      ${schedules.length ? schedules.map((s) => `
        <div class="card card-stack">
          <div class="card-body">
            <div class="task-top">
              <h3>${esc(s.name)}</h3>
              <span class="badge ${s.enabled ? "badge-ok" : "badge-warn"}">${s.enabled ? "已启用" : "已暂停"}</span>
            </div>
            <div class="small"><strong>Cron：</strong><code>${esc(s.cron_expr)}</code> · <strong>模式：</strong>${esc(s.mode)} · <strong>项目：</strong>${esc(s.project_id || "通用")}${s.preset ? ` · <strong>档位：</strong><code>#${esc(s.preset)}</code>` : ""}</div>
            <p class="muted small" style="margin:8px 0">${esc(s.prompt)}</p>
            <div class="small muted">上次运行：${esc(fmtTime(s.last_run_at))} · ${esc(s.last_status || "未运行")}</div>
          </div>
          <div class="card-actions">
            <button class="btn btn-sm btn-ok" data-run-sched="${esc(s.id)}">立即运行</button>
            <button class="btn btn-sm" data-toggle-sched="${esc(s.id)}">${s.enabled ? "暂停" : "启用"}</button>
            <button class="btn btn-sm" data-edit-sched="${esc(s.id)}">编辑</button>
            <button class="btn btn-sm btn-danger" data-del-sched="${esc(s.id)}">删除</button>
          </div>
        </div>
      `).join("") : `<div class="card muted">暂无定时任务，点击右上角创建一个。</div>`}
    </div>
    <h3 style="margin:0 0 10px">最近执行记录</h3>
    <div class="table-wrap">
      <table>
        <thead><tr><th>开始时间</th><th>耗时</th><th>定时任务</th><th>状态</th><th>关联任务</th><th>摘要</th></tr></thead>
        <tbody>
          ${runs.length ? runs.map((r, idx) => {
            const schedLabel = r.schedule_name || r.schedule_id;
            const summaryRaw = String(r.summary || "");
            const summaryPreview = summaryRaw.replace(/\s+/g, " ").trim().slice(0, 80) + (summaryRaw.length > 80 ? "…" : "");
            return `
            <tr>
              <td class="muted small">${esc(fmtTime(r.started_at))}</td>
              <td class="mono small">${esc(runDurationText(r))}</td>
              <td>
                <div><strong>${esc(schedLabel)}</strong>${r.schedule_mode ? ` <span class="badge">${esc(r.schedule_mode)}</span>` : ""}</div>
                <div class="muted small mono">${esc(r.schedule_id)}</div>
              </td>
              <td><span class="badge">${esc(r.status)}</span></td>
              <td>${r.task_id ? `<button type="button" class="btn btn-sm btn-ghost mono" data-sched-task-id="${esc(r.task_id)}">${esc(r.task_id)}</button>` : `<span class="muted">-</span>`}</td>
              <td>
                <div class="sched-summary-cell">
                  <span class="small">${esc(summaryPreview || "（无摘要）")}</span>
                  <button type="button" class="btn btn-sm" data-sched-summary-idx="${idx}">查看摘要</button>
                </div>
              </td>
            </tr>
          `;
          }).join("") : `<tr><td colspan="6" class="muted">暂无执行历史</td></tr>`}
        </tbody>
      </table>
    </div>
  `;

  $$("[data-sched-task-id]").forEach((btn) => {
    btn.onclick = () => openTaskDrawer(btn.dataset.schedTaskId, "plan", { syncHash: false });
  });
  $$("[data-sched-summary-idx]").forEach((btn) => {
    btn.onclick = () => {
      const idx = Number(btn.dataset.schedSummaryIdx);
      const run = runs[idx];
      if (!run) return;
      const title = `执行摘要：${run.schedule_name || run.schedule_id}`;
      openModal(title, `
        <div class="small muted" style="margin-bottom:10px">时间：${esc(fmtTime(run.started_at))} · 耗时：${esc(runDurationText(run))} · 状态：${esc(run.status)}${run.task_id ? ` · 关联任务：${esc(run.task_id)}` : ""}</div>
        <div class="md-panel">${renderMarkdown(run.summary || "（无摘要）")}</div>
      `);
    };
  });

  $("#btn-add-sched").onclick = () => openScheduleModal(null);
  $$("[data-run-sched]").forEach((btn) => {
    btn.onclick = () => withBusy(btn, async () => {
      try {
        await api(`/api/schedules/${encodeURIComponent(btn.dataset.runSched)}/run`, { method: "POST" });
        toast("已触发立即执行");
        setTimeout(render, 800);
      } catch (err) {
        toast("触发失败：" + err.message);
      }
    });
  });
  $$("[data-toggle-sched]").forEach((btn) => {
    btn.onclick = () => withBusy(btn, async () => {
      const s = schedules.find((x) => x.id === btn.dataset.toggleSched);
      if (!s) return;
      await api(`/api/schedules/${encodeURIComponent(s.id)}`, {
        method: "PUT",
        body: JSON.stringify({ ...s, enabled: !s.enabled }),
      });
      toast(s.enabled ? "已暂停" : "已启用");
      render();
    });
  });
  $$("[data-edit-sched]").forEach((btn) => {
    btn.onclick = () => {
      const s = schedules.find((x) => x.id === btn.dataset.editSched);
      if (s) openScheduleModal(s);
    };
  });
  $$("[data-del-sched]").forEach((btn) => {
    btn.onclick = async () => {
      if (!(await confirmDialog("确定删除这个定时任务？", { danger: true }))) return;
      return withBusy(btn, async () => {
        try {
          await api(`/api/schedules/${encodeURIComponent(btn.dataset.delSched)}`, { method: "DELETE" });
          toast("已删除定时任务");
          render();
        } catch (err) {
          toast("删除失败：" + err.message, "error");
        }
      });
    };
  });
}

function openScheduleModal(sched) {
  const isEdit = Boolean(sched);
  const s = sched || { name: "", project_id: "", cron_expr: "0 9 * * *", mode: "inspect", prompt: "", preset: "", enabled: true };
  const meta = (state && state.scheduleMeta && typeof state.scheduleMeta === "object") ? state.scheduleMeta : {};
  const tzLabel = meta.timezone_label || meta.timezone || "宿主机本地时区";
  const taskModeLabel = meta.require_plan_approval === false
    ? "task（发起工程任务，规划后自动开发）"
    : "task（发起待确认工程任务，AWAITING_GO）";
  const projOpts = [
    `<option value="">不限定项目</option>`,
    ...state.projects.map((p) => `<option value="${esc(p.id)}" ${s.project_id === p.id ? "selected" : ""}>${esc(p.label)}</option>`),
  ].join("");
  const curPreset = String(s.preset || "").trim();
  const knownPresets = [
    ["", "默认"],
    ["fast", "#fast（轻量）"],
    ["heavy", "#heavy（深度）"],
  ];
  const presetOpts = [
    ...knownPresets.map(([val, label]) => `<option value="${esc(val)}" ${curPreset === val ? "selected" : ""}>${esc(label)}</option>`),
    ...(curPreset && !knownPresets.some(([val]) => val === curPreset)
      ? [`<option value="${esc(curPreset)}" selected>#${esc(curPreset)}</option>`]
      : []),
  ].join("");
  openModal(isEdit ? "编辑定时任务" : "新建定时任务", `
    <form id="sched-form">
      <div class="field"><label>任务名称</label><input name="name" value="${esc(s.name)}" placeholder="例如：每日仓库健康巡检" required></div>
      <div class="field-row">
        <div class="field"><label>目标项目</label><select name="project_id">${projOpts}</select></div>
        <div class="field"><label>执行模式</label><select name="mode"><option value="inspect" ${s.mode === "inspect" ? "selected" : ""}>inspect（只读巡检推飞书）</option><option value="task" ${s.mode === "task" ? "selected" : ""}>${esc(taskModeLabel)}</option></select></div>
      </div>
      <div class="field"><label>思考档位（preset）</label><select name="preset">${presetOpts}</select></div>
      <div class="field">
        <label>Cron 表达式（分 时 日 月 周，${esc(tzLabel)}）</label>
        <input name="cron_expr" value="${esc(s.cron_expr)}" required>
        <div class="toolbar-group" style="margin-top:6px">
          <button type="button" class="btn btn-sm" data-cron="0 9 * * *">每天 09:00</button>
          <button type="button" class="btn btn-sm" data-cron="0 10 * * 1-5">工作日 10:00</button>
          <button type="button" class="btn btn-sm" data-cron="0 */6 * * *">每 6 小时</button>
        </div>
      </div>
      <div class="field"><label>提示词 / 巡检指令</label><textarea name="prompt" rows="4" required>${esc(s.prompt)}</textarea></div>
      <div class="toolbar-group" style="justify-content:flex-end">
        <button type="button" class="btn" id="sched-cancel">取消</button>
        <button type="submit" class="btn btn-primary">保存</button>
      </div>
    </form>
  `, (root) => {
    const form = root.querySelector("#sched-form");
    root.querySelector("#sched-cancel").onclick = closeModal;
    root.querySelectorAll("[data-cron]").forEach((b) => {
      b.onclick = () => { form.cron_expr.value = b.dataset.cron; };
    });
    form.onsubmit = (e) => {
      e.preventDefault();
      const submit = form.querySelector("[type=submit]");
      return withBusy(submit, async () => {
        try {
          const presetVal = String(form.preset?.value ?? "").trim();
          const payload = {
            name: form.name.value.trim(),
            project_id: form.project_id.value || null,
            cron_expr: form.cron_expr.value.trim(),
            mode: form.mode.value,
            prompt: form.prompt.value.trim(),
            preset: presetVal || null,
            enabled: s.enabled ?? true,
          };
          if (isEdit) {
            await api(`/api/schedules/${encodeURIComponent(s.id)}`, { method: "PUT", body: JSON.stringify(payload) });
          } else {
            await api("/api/schedules", { method: "POST", body: JSON.stringify(payload) });
          }
          closeModal();
          toast("定时任务已保存");
          render();
        } catch (err) {
          toast("保存失败：" + err.message, "error");
        }
      });
    };
  });
}

/* ==================== TAB 5: MODELS & SYSTEM ==================== */
async function renderModels(container) {
  const daysParam = state.tokenDays || "all";
  const [roles, tokenData, tierMetrics, overview] = await Promise.all([
    api("/api/roles"),
    api(`/api/metrics/tokens?days=${encodeURIComponent(daysParam)}`).catch(() => ({
      days: daysParam,
      summary: {},
      by_model: [],
      by_stage: [],
      by_project: [],
      top_tasks: [],
      has_estimated: false,
    })),
    api("/api/metrics/tiers").catch(() => ({})),
    api("/api/overview"),
  ]);

  const summary = tokenData.summary || {};
  const view = state.tokenView || "model";

  const renderTokenViewTable = () => {
    if (view === "model") {
      const rows = (tokenData.by_model || []).map((m) => `
        <tr>
          <td><code>${esc(m.model)}</code></td>
          <td>${m.cli ? `<span class="badge">${esc(m.cli)}</span>` : `<span class="muted">-</span>`}</td>
          <td class="mono">${m.calls || 0}</td>
          <td class="mono">${m.tasks || 0}</td>
          <td class="mono">${esc(fmtTokens(m.total_tokens))}</td>
          <td class="mono">${esc(fmtTokens(m.non_cached_tokens))}</td>
          <td class="mono">${esc(fmtPct(m.cache_hit_rate))}</td>
          <td class="mono">${esc(fmtTokens(m.output_tokens))}${Number(m.reasoning_tokens || 0) > 0 ? `<span class="tok-sub">思考 ${esc(fmtTokens(m.reasoning_tokens))}</span>` : ""}</td>
          <td class="mono">${esc(fmtTokens(m.avg_tokens_per_call))}<span class="tok-sub">非缓存 ${esc(fmtTokens(m.avg_non_cached_per_call))}</span></td>
        </tr>
      `).join("");
      return `<div class="table-wrap"><table>
        <thead><tr><th>模型</th><th>CLI</th><th>调用次数</th><th>涉及任务</th><th>总 Tokens（含缓存）</th><th>非缓存 Tokens</th><th>缓存命中率</th><th>输出 / 思考</th><th>均耗 / 次</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="9" class="muted">当前时间范围内暂无调用数据</td></tr>`}</tbody>
      </table></div>`;
    }
    if (view === "stage") {
      const rows = (tokenData.by_stage || []).map((st) => `
        <tr>
          <td><span class="tok-legend-item"><span class="tok-dot" data-stage="${esc(st.stage)}"></span><strong>${esc(stageLabel(st.stage))}</strong></span></td>
          <td class="mono">${st.calls || 0}</td>
          <td class="mono">${st.tasks || 0}</td>
          <td class="mono">${esc(fmtTokens(st.total_tokens))}</td>
          <td class="mono">${esc(fmtTokens(st.non_cached_tokens))}</td>
          <td class="mono">${esc(fmtPct(st.cache_hit_rate))}</td>
          <td class="mono">${Number(st.share_pct || 0).toFixed(1)}%</td>
          <td class="mono">${Number(st.non_cached_share_pct || 0).toFixed(1)}%</td>
          <td class="mono">${esc(fmtTokens(st.avg_tokens_per_call))}</td>
        </tr>
      `).join("");
      return `<div class="table-wrap"><table>
        <thead><tr><th>流水线环节</th><th>调用次数</th><th>涉及任务</th><th>总 Tokens（含缓存）</th><th>非缓存 Tokens</th><th>缓存命中率</th><th>总吞吐占比</th><th>非缓存占比</th><th>均耗 / 次</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="9" class="muted">当前时间范围内暂无环节数据</td></tr>`}</tbody>
      </table></div>`;
    }
    if (view === "project") {
      const rows = (tokenData.by_project || []).map((p) => `
        <tr>
          <td><strong>${esc(p.project_id)}</strong></td>
          <td class="mono">${p.tasks || 0}</td>
          <td class="mono">${p.calls || 0}</td>
          <td class="mono">${esc(fmtTokens(p.total_tokens))}</td>
          <td class="mono">${esc(fmtTokens(p.non_cached_tokens))}</td>
          <td class="mono">${esc(fmtPct(p.cache_hit_rate))}</td>
          <td class="mono">${esc(fmtTokens(p.avg_tokens_per_task))} / ${esc(fmtTokens(p.avg_non_cached_per_task))}</td>
        </tr>
      `).join("");
      return `<div class="table-wrap"><table>
        <thead><tr><th>项目</th><th>任务数</th><th>调用次数</th><th>总 Tokens（含缓存）</th><th>非缓存 Tokens</th><th>缓存命中率</th><th>任务均耗（总 / 非缓存）</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="7" class="muted">当前时间范围内暂无项目数据</td></tr>`}</tbody>
      </table></div>`;
    }
    const rows = (tokenData.top_tasks || []).map((t) => {
      const tid = String(t.task_id || "");
      const isSchedule = tid.startsWith("schedule-");
      const isRelDesign = tid.startsWith("reldesign--");
      const isSynthetic = isSchedule || isRelDesign;
      const relParts = [];
      if (t.release_recipe && t.release_recipe !== "legacy") relParts.push(t.release_recipe);
      if (t.release_status) relParts.push(t.release_status);
      const verifyBadge = t.release_verify_passed === true
        ? ` <span class="badge" data-tone="ok">核验通过</span>`
        : (t.release_verify_passed === false ? ` <span class="badge" data-tone="danger">核验失败</span>` : "");
      return `
        <tr ${isSynthetic ? "" : `class="clickable" data-top-task-id="${esc(t.task_id)}" tabindex="0" role="button" aria-label="打开任务 ${esc(t.task_id)} Token 明细"`}>
          <td><strong>${esc(t.task_id)}</strong>${t.tier ? ` <span class="badge tier-badge" data-tier="${esc(t.tier)}">${esc(t.tier)}</span>` : ""}${t.has_estimated ? ` <span class="badge tok-est-badge">估算</span>` : ""}</td>
          <td>${statusBadge(t.status || "UNKNOWN")}</td>
          <td>${esc(t.project_id || "-")}</td>
          <td class="small">${relParts.length ? `<span class="mono">${esc(relParts.join(" · "))}</span>` : `<span class="muted">—</span>`}${verifyBadge}</td>
          <td class="mono">${t.calls || 0}</td>
          <td class="mono">${esc(fmtTokens(t.total_tokens))}</td>
          <td class="mono">${esc(fmtTokens(t.non_cached_tokens))}</td>
          <td class="mono">${esc(fmtPct(t.cache_hit_rate))}</td>
          <td class="small muted">${esc((t.request_text || (isSchedule ? "定时巡检任务" : (isRelDesign ? "发布方案起草" : "-"))).slice(0, 60))}</td>
        </tr>
      `;
    }).join("");
    return `<div class="table-wrap"><table>
      <thead><tr><th>任务 ID</th><th>状态</th><th>项目</th><th>发布 / 核验</th><th>轮次</th><th>总 Tokens（含缓存）</th><th>非缓存 Tokens</th><th>缓存命中率</th><th>需求摘要</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="9" class="muted">当前时间范围内暂无任务消耗记录</td></tr>`}</tbody>
    </table></div>`;
  };

  const tierRows = ["S", "M", "L"].map((tier) => {
    const t = (tierMetrics && tierMetrics[tier]) || {};
    const avgDur = Number(t.avg_duration_sec || 0).toFixed(1) + "s";
    const avgRework = Number(t.avg_rework || 0).toFixed(2);
    const escRate = (Number(t.escalation_rate || 0) * 100).toFixed(1) + "%";
    const avgTok = Number(t.avg_tokens || 0) > 0
      ? `${fmtTokens(t.avg_tokens)} / ${fmtTokens(t.avg_non_cached_tokens || 0)}`
      : "-";
    return `
      <tr>
        <td><span class="badge tier-badge" data-tier="${esc(tier)}">${esc(tier)}</span></td>
        <td class="mono">${t.tasks || 0}</td>
        <td class="mono">${esc(avgDur)}</td>
        <td class="mono">${esc(avgRework)}</td>
        <td class="mono">${esc(escRate)}</td>
        <td class="mono">${esc(avgTok)}</td>
      </tr>
    `;
  }).join("");

  const diskFreeGb = overview.disk && overview.disk.free ? (overview.disk.free / 1e9).toFixed(1) + " GB" : "-";
  const poolCooldowns = Array.isArray(overview.pool_cooldowns) ? overview.pool_cooldowns : [];
  const cooldownSectionHtml = poolCooldowns.length
    ? `
      <section class="cooldown-section" aria-label="额度池熔断冷却">
        <div class="cooldown-head">
          <div class="toolbar-group">
            <h3>额度池熔断冷却</h3>
            <span class="badge" data-tone="signal">${poolCooldowns.length} 个冷却中</span>
          </div>
          <button type="button" id="btn-clear-all-cooldowns" class="btn btn-sm">一键全部解除</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>额度池</th><th>触发模型</th><th>熔断原因</th><th>预计恢复时间</th><th>操作</th></tr></thead>
            <tbody>
              ${poolCooldowns.map((item) => `
                <tr data-cooldown-pool="${esc(item.pool_key)}">
                  <td><code>${esc(item.pool_key)}</code></td>
                  <td><code>${esc(item.source_model || "-")}</code></td>
                  <td>
                    <div class="cooldown-reason">${esc(item.reason || "-")}</div>
                    ${item.hit_at ? `<div class="muted small mono">触发于 ${esc(fmtTime(item.hit_at))}</div>` : ""}
                  </td>
                  <td>
                    <div class="mono">${esc(fmtTime(item.cooldown_until))}</div>
                    <div class="muted small mono">剩余 ${esc(fmtDuration(item.remaining_sec))}</div>
                  </td>
                  <td><button type="button" class="btn btn-sm" data-clear-pool="${esc(item.pool_key)}">解除冷却</button></td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </section>
    `
    : `
      <section class="cooldown-section" aria-label="额度池熔断冷却">
        <div class="cooldown-head">
          <h3>额度池熔断冷却</h3>
          <span class="badge" data-tone="ok">全部正常</span>
        </div>
        <div class="cooldown-healthy-bar small muted">当前所有额度池均处于健康可用状态，无熔断冷却记录。</div>
      </section>
    `;
  const rangeOpts = [["all", "全部"], ["1", "近 24h"], ["7", "近 7 天"], ["30", "近 30 天"]];
  const viewOpts = [["model", "按模型"], ["stage", "按环节"], ["project", "按项目"], ["tasks", "高消耗任务 Top 10"]];

  const modelHealthObj = overview && overview.model_health && typeof overview.model_health === "object" ? overview.model_health : {};
  const modelHealthRows = Object.entries(modelHealthObj).map(([modelName, c]) => {
    const m = c && typeof c === "object" ? c : {};
    const rlHits = Number(m.rate_limit_hits || 0);
    const capHits = Number(m.capacity_hits || 0);
    return `
      <tr>
        <td><code>${esc(modelName)}</code></td>
        <td class="mono">${Number(m.starts || 0)}</td>
        <td class="mono">${Number(m.completions || 0)}</td>
        <td class="mono">${capHits > 0 ? `<span class="badge" data-tone="signal">${capHits}</span>` : "0"}</td>
        <td class="mono">${rlHits > 0 ? `<span class="badge" data-tone="danger">${rlHits}</span>` : "0"}</td>
        <td class="mono">${Number(m.resumes || 0)}</td>
        <td class="mono">${Number(m.failovers || 0)}</td>
      </tr>
    `;
  }).join("");

  const policy = overview && overview.pipeline_policy && typeof overview.pipeline_policy === "object" ? overview.pipeline_policy : null;
  const escCfg = policy && policy.escalation && typeof policy.escalation === "object" ? policy.escalation : {};
  const boolText = (val) => (val ? "开启" : "关闭");
  const concPending = Boolean(policy && policy.issue_plan_concurrency_pending_restart);
  const concBadge = concPending
    ? ` <span class="badge" data-tone="signal">配置值 ${Number(policy.issue_plan_concurrency_configured || 0)}，需重启生效</span>`
    : "";
  const policyPanelHtml = policy ? `
    <h3 style="margin:6px 0 10px">Pipeline 有效策略（只读）</h3>
    <div class="card policy-grid">
      <div class="policy-item"><span class="muted small">方案人工确认</span><strong>${boolText(policy.require_plan_approval)}</strong></div>
      <div class="policy-item"><span class="muted small">最大返工轮次</span><strong class="mono">${Number(policy.max_rework ?? 0)}</strong></div>
      <div class="policy-item"><span class="muted small">PR 合并方式</span><strong class="mono">${esc(policy.merge_method || "squash")}</strong></div>
      <div class="policy-item"><span class="muted small">Codex 后端</span><strong class="mono">${esc(policy.codex_backend || "exec")}</strong></div>
      <div class="policy-item"><span class="muted small">方案交叉复核</span><strong>${boolText(policy.plan_review)}</strong></div>
      <div class="policy-item"><span class="muted small">需求自动分诊</span><strong>${boolText(policy.triage)}</strong></div>
      <div class="policy-item"><span class="muted small">空 Diff / 重复 Diff 熔断</span><strong>${boolText(policy.abort_on_empty_diff)} / ${boolText(policy.abort_on_identical_diff)}</strong></div>
      <div class="policy-item"><span class="muted small">Issue 规划生效并发度</span><div><strong class="mono">${Number(policy.issue_plan_concurrency ?? 0)}</strong>${concBadge}</div></div>
      <div class="policy-item"><span class="muted small">自动升档阈值 (S / M)</span><strong class="mono">S &lt;= ${Number(escCfg.max_files_S ?? 3)} 文件 / ${Number(escCfg.max_lines_S ?? 120)} 行 · M &lt;= ${Number(escCfg.max_files_M ?? 10)} 文件 / ${Number(escCfg.max_lines_M ?? 600)} 行</strong></div>
    </div>
  ` : "";

  const feishuNotifyMode = String(overview.feishu_notify_mode || "concise").toLowerCase();
  const feishuModeLabel = feishuNotifyMode === "verbose" ? "详细" : (feishuNotifyMode === "concise" ? "精简" : feishuNotifyMode);
  const feishuStatusText = overview.feishu_enabled ? `OK 已启用 · ${feishuModeLabel}` : `未启用 · ${feishuModeLabel}`;

  container.innerHTML = `
    <div class="stats-row">
      <div class="stat-card"><div class="stat-label">飞书通知</div><div class="stat-value" style="font-size:18px">${esc(feishuStatusText)}</div></div>
      <div class="stat-card"><div class="stat-label">代理配置</div><div class="stat-value" style="font-size:18px">${overview.proxy_configured ? "OK 已配置" : "直连"}</div></div>
      <div class="stat-card"><div class="stat-label">磁盘剩余</div><div class="stat-value" style="font-size:18px">${esc(diskFreeGb)}</div></div>
      <div class="stat-card">
        <div class="stat-label">活跃 Worktree</div>
        <div class="toolbar-group" style="margin-top:6px;justify-content:space-between">
          <strong style="font-size:20px">${overview.worktree_count || 0}</strong>
          <button id="btn-clean-wt" class="btn btn-sm">清理废弃</button>
        </div>
      </div>
    </div>

    ${cooldownSectionHtml}

    <div class="tok-panel-head">
      <h3>Token 消耗与多视角分析</h3>
      <div class="tok-range-group" role="group" aria-label="统计时间范围">
        ${rangeOpts.map(([val, label]) => `<button type="button" class="btn btn-sm ${daysParam === val ? "btn-primary" : ""}" data-token-days="${val}">${label}</button>`).join("")}
      </div>
    </div>
    <div class="tok-stats-row">
      <div class="stat-card"><div class="stat-label">总吞吐 Tokens（含缓存）</div><div class="stat-value" style="font-size:22px">${esc(fmtTokens(summary.total_tokens))}</div><div class="tok-stat-sub">${summary.calls || 0} 次调用 · ${summary.tasks || 0} 个任务</div></div>
      <div class="stat-card"><div class="stat-label">非缓存净 Tokens</div><div class="stat-value" style="font-size:22px">${esc(fmtTokens(summary.non_cached_tokens))}</div><div class="tok-stat-sub">新输入 + 缓存写入 + 输出</div></div>
      <div class="stat-card"><div class="stat-label">Prompt 缓存命中率</div><div class="stat-value" style="font-size:22px">${esc(fmtPct(summary.cache_hit_rate))}</div><div class="tok-stat-sub">缓存读取 ${esc(fmtTokens(summary.cached_input_tokens))}</div></div>
      <div class="stat-card"><div class="stat-label">任务均耗 Tokens</div><div class="stat-value" style="font-size:22px">${esc(fmtTokens(summary.avg_tokens_per_task))}</div><div class="tok-stat-sub">非缓存均耗 ${esc(fmtTokens(summary.avg_non_cached_per_task))} / 任务</div></div>
    </div>
    ${tokenData.has_estimated ? `<div class="tok-note">提示：当前窗口包含由历史截断日志估算回填的记录，新产生的调用均为精确采集。</div>` : ""}
    <div class="subtabs" style="padding:0 0 10px;border:none" role="tablist" aria-label="Token 统计视角">
      ${viewOpts.map(([val, label]) => `<button type="button" role="tab" aria-selected="${view === val ? "true" : "false"}" data-token-view="${val}" class="${view === val ? "active" : ""}">${label}</button>`).join("")}
    </div>
    ${renderTokenViewTable()}

    <h3 style="margin:6px 0 10px">需求档位统计</h3>
    <div class="table-wrap">
      <table>
        <thead><tr><th>档位</th><th>任务数</th><th>平均耗时</th><th>平均返工</th><th>升档率</th><th>平均 Tokens（总 / 非缓存）</th></tr></thead>
        <tbody>${tierRows}</tbody>
      </table>
    </div>

    <h3 style="margin:6px 0 10px">模型运行健康（含 429 限流）</h3>
    <div class="table-wrap">
      <table>
        <thead><tr><th>模型</th><th>启动</th><th>完成</th><th>满载</th><th>429 限流</th><th>续跑</th><th>Failover</th></tr></thead>
        <tbody>${modelHealthRows || `<tr><td colspan="7" class="muted">暂无模型健康日志数据</td></tr>`}</tbody>
      </table>
    </div>

    ${policyPanelHtml}

    <h3 style="margin:6px 0 10px">角色模型链摘要（只读）</h3>
    <div class="grid">
      ${Object.entries(roles).map(([rname, r]) => {
        const fbList = Array.isArray(r.fallback) ? r.fallback : [];
        const fbHtml = fbList.length
          ? `<div class="role-summary-fb">${fbList.map((f) => `<span class="badge mono">${esc(f.cli)}/${esc(f.model)} (${esc(f.effort)})</span>`).join(" ")}</div>`
          : `<div class="muted small">无备选模型链</div>`;
        return `
        <article class="card card-stack role-summary-card" data-role-summary="${esc(rname)}">
          <div class="card-body">
            <div class="task-top">
              <h3>${esc(r.name || rname)}</h3>
              <span class="badge">${esc(rname)}</span>
            </div>
            <div class="role-summary-primary mono small">
              <span>${esc(r.cli)}</span> · <code>${esc(r.model)}</code> · <span class="badge">${esc(r.effort)}</span>${r.service_tier ? ` <span class="badge" data-tone="run">${esc(r.service_tier)}</span>` : ""}
            </div>
            <div class="muted small mono role-summary-timeouts">超时 ${Number(r.timeout_sec || 0)}s · 静默 ${Number(r.idle_timeout_sec || 0)}s · 心跳 ${Number(r.heartbeat_sec || 0)}s</div>
            ${fbHtml}
          </div>
          <div class="card-actions">
            <button type="button" class="btn btn-sm" data-goto-bot="${esc(rname)}">前往 Bot 中心编辑</button>
          </div>
        </article>
        `;
      }).join("")}
    </div>
  `;

  $$("[data-token-days]").forEach((btn) => {
    btn.onclick = () => {
      state.tokenDays = btn.dataset.tokenDays;
      localStorage.setItem("devflow-token-days", state.tokenDays);
      render();
    };
  });
  $$("[data-token-view]").forEach((btn) => {
    btn.onclick = () => {
      state.tokenView = btn.dataset.tokenView;
      localStorage.setItem("devflow-token-view", state.tokenView);
      render();
    };
  });
  $$("[data-top-task-id]").forEach((row) => {
    const goTask = () => openTaskDrawer(row.dataset.topTaskId, "tokens", { syncHash: state.tab === "tasks" });
    row.onclick = goTask;
    row.onkeydown = (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      goTask();
    };
  });

  $("#btn-clean-wt").onclick = async () => {
    if (!(await confirmDialog("确定清理所有废弃 worktree？", { danger: true }))) return;
    return withBusy($("#btn-clean-wt"), async () => {
      try {
        const res = await api("/api/system/cleanup-worktrees", { method: "POST" });
        toast(`已清理 ${(res.cleaned_task_ids || []).length} 个废弃 worktree`);
        render();
      } catch (err) {
        toast("清理失败：" + err.message, "error");
      }
    });
  };

  $$("[data-clear-pool]").forEach((btn) => {
    btn.onclick = async () => {
      const poolKey = btn.dataset.clearPool;
      if (!poolKey) return;
      return withBusy(btn, async () => {
        try {
          await api(`/api/system/pool-cooldowns/${encodeURIComponent(poolKey)}`, { method: "DELETE" });
          toast(`已解除额度池 ${poolKey} 的熔断冷却`);
          render();
        } catch (err) {
          toast("解除失败：" + err.message, "error");
        }
      });
    };
  });

  const btnClearAllCooldowns = $("#btn-clear-all-cooldowns");
  if (btnClearAllCooldowns) {
    btnClearAllCooldowns.onclick = async () => {
      if (!(await confirmDialog("确定解除全部额度池的熔断冷却？"))) return;
      return withBusy(btnClearAllCooldowns, async () => {
        try {
          await api("/api/system/pool-cooldowns", { method: "DELETE" });
          toast("已解除全部额度池熔断冷却");
          render();
        } catch (err) {
          toast("解除失败：" + err.message, "error");
        }
      });
    };
  }

  $$("[data-goto-bot]").forEach((btn) => {
    btn.onclick = () => {
      state.pendingEditBotId = btn.dataset.gotoBot || null;
      navigateToTab("bots");
    };
  });
}

/* ==================== BOOTSTRAP ==================== */
async function applyRouteAndRender() {
  const route = resolveInitialRoute();
  state.tab = route.tab;
  if (typeof localStorage !== "undefined") localStorage.setItem("devflow-tab", state.tab);
  if (route.normalizeUrl) {
    const url = new URL(window.location.href);
    url.hash = "#/tasks";
    window.history.replaceState({}, "", url);
  }
  await render();
  if (route.taskId) {
    await openTaskDrawer(route.taskId, route.sub);
  }
}

function bindGlobalEvents() {
  $$("#nav button").forEach((btn) => {
    btn.onclick = () => {
      navigateToTab(btn.dataset.tab);
    };
  });
  $("#btn-refresh").onclick = () => withBusy($("#btn-refresh"), () => render());
  $("#btn-theme").onclick = () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    localStorage.setItem("devflow-theme", state.theme);
    applyTheme();
  };
  $("#btn-logout").onclick = () => withBusy($("#btn-logout"), async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
      resetSessionState({ preserveUrl: false });
      showLogin();
    } catch (err) {
      toast("退出失败：" + err.message, "error");
    }
  });
  $("#drawer-close").onclick = closeDrawer;
  bindBackdropDismiss($("#drawer-backdrop"), () => closeDrawer());
  $("#modal-close").onclick = closeModal;
  bindBackdropDismiss($("#modal-backdrop"), () => closeModal());
  $("#login-form").onsubmit = (e) => {
    e.preventDefault();
    const submit = e.target.querySelector("[type=submit]");
    return withBusy(submit, async () => {
    const errEl = $("#login-error");
    errEl.classList.add("hidden");
    try {
      await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ token: $("#login-token").value.trim() }),
      });
      $("#login-token").value = "";
      hideLogin();
      const ok = await loadAuthAndChrome();
      if (ok) await applyRouteAndRender();
    } catch (err) {
      errEl.textContent = err.message || "令牌无效";
      errEl.classList.remove("hidden");
    }
    });
  };
}

window.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (closeTopOverlay()) event.preventDefault();
    return;
  }
  if (event.key !== "Tab") return;
  const entry = overlayStack[overlayStack.length - 1];
  if (!entry) return;
  const root = entry.el.querySelector(".dialog") || entry.el;
  const focusable = $$(FOCUSABLE).filter((node) => root.contains(node) && !node.closest(".hidden"));
  if (!focusable.length) { event.preventDefault(); root.focus(); return; }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});
function handleHashChange() {
  const prevTab = state.tab;
  const route = parseHash();
  if (route.invalid) {
    const url = new URL(window.location.href);
    url.hash = "#/tasks";
    window.history.replaceState({}, "", url);
  }
  const nextTab = route.tab || "tasks";
  if (prevTab !== nextTab) {
    if (typeof stopBoardPoll === "function") stopBoardPoll();
    if (typeof stopLiveTicker === "function") stopLiveTicker();
  }
  state.tab = nextTab;
  if (typeof localStorage !== "undefined") localStorage.setItem("devflow-tab", state.tab);
  if (route.taskId && /^[A-Za-z0-9_.-]+$/.test(route.taskId)) {
    if (prevTab !== state.tab) render();
    openTaskDrawer(route.taskId, route.sub, { syncHash: false });
  } else {
    if (state.drawerTaskId || overlayStack.some((entry) => entry.el.id === "drawer")) closeDrawer({ syncUrl: false });
    render();
  }
}
window.addEventListener("hashchange", handleHashChange);
applyTheme();
mountIcons();
bindGlobalEvents();
loadAuthAndChrome().then(async (ok) => {
  if (!ok) return;
  await applyRouteAndRender();
});
