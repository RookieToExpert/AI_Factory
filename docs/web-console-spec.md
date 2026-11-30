# DevFlow Web Console — Implementation Specification

## Goal
Build an ultra-lightweight, zero-Node-build, **LAN-accessible Web Control Console** (`http://0.0.0.0:8787`, accessible from other computers/phones on the LAN via `http://<lan-ip>:8787`) embedded directly inside the DevFlow Python process (`devflow.main serve`) and also runnable standalone (`devflow.main web`).

It must stay 100% faithful to DevFlow's core principles:
- **Single Source of Truth**: reads/writes the exact same `state.db`, `config.yaml`, `logs/`, and `memory/` directory.
- **Zero extra pip dependencies**: use Python 3.14 stdlib (`http.server.ThreadingHTTPServer`, `sqlite3`, `urllib`, `json`, `threading`, `subprocess`, `secrets`, `hmac`) + already-installed `PyYAML`.
- **Zero frontend build toolchain**: clean, modern, responsive SPA in `devflow/static/{index.html,styles.css,app.js}` (vanilla ES modules + clean CSS, dark/light theme toggle, clean Chinese UI, works well on both desktop and mobile).
- **LAN-safe security**:
  - Default bind `0.0.0.0:8787` (configurable under `web:` in `config.yaml`).
  - **Access token authentication for LAN clients**: auto-generate a 32-byte URL-safe random token stored at `cfg.web.auth_token_file` (default `~/dev/devflow/bots/web_token`, `chmod 600`) on first startup if missing.
  - Requests from non-loopback IPs (`client_address[0]` not in `{"127.0.0.1", "::1"}`, or always when `require_auth_local=true`) MUST authenticate via `HttpOnly; SameSite=Lax` cookie (`POST /api/auth/login` with constant-time `hmac.compare_digest`) or `Authorization: Bearer <token>`. Loopback (`127.0.0.1`/`::1`) works seamlessly without login by default (`require_auth_local: false`).
  - NEVER return Feishu App Secrets, raw `.env` file contents, or `web_token` in any API response or log line, and sanitize/confine all file paths against path traversal (`..`).
- **Backwards compatible**: all existing 15 tests in `tests/test_pipeline.py` MUST continue to pass unchanged.

---

## Architecture & Module Breakdown

### 1. Config Extension (`devflow/config.py` + `config.yaml`)
Add an optional `WebConfig` dataclass to `AppConfig` (with safe defaults so existing callers of `AppConfig(...)` in tests still work without passing `web`):
```python
@dataclass(frozen=True)
class WebConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8787
    auth_token_file: Path | None = None
    require_auth_local: bool = False
```
Add `web: WebConfig = field(default_factory=WebConfig)` and `config_path: Path | None = None` to `AppConfig`, plus:
- `@property def memory_dir(self) -> Path: return self.data_dir / "memory"`
- `@property def web_token_path(self) -> Path: return self.web.auth_token_file or (self.data_dir / "bots" / "web_token")`
- Parse optional `web:` block in `load_config(path)` and store `config_path=cfg_path`.
- Add `web:` section to `config.yaml`:
  ```yaml
  web:
    enabled: true
    host: 0.0.0.0
    port: 8787
    auth_token_file: ~/dev/devflow/bots/web_token
    require_auth_local: false
  ```

### 2. Three-Layer Transparent Memory (`devflow/memory.py`)
Store human-editable Markdown memory files under `cfg.memory_dir`:
- `memory/global.md` — shared across all 4 roles & all projects
- `memory/projects/<project_id>.md` — per-project notes (also expose read-only view of `repos/<project_id>/AGENTS.md` if present)
- `memory/roles/<role>.md` — per-role preferences for `supervisor`, `dev`, `audit`, `release`

Provide `MemoryStore(memory_dir: Path, repos_dir: Path)`:
- `list_entries(project_ids: Iterable[str]) -> dict`: returns structured list of global, projects (with `content`, `updated_at`, and read-only `repo_agents_md` if mirror has `AGENTS.md`), and roles (`supervisor`, `dev`, `audit`, `release`).
- `read(scope: str, key: str | None = None) -> str`: validates `scope in {"global", "project", "role"}` and strict regex `^[a-zA-Z0-9_-]{1,64}$` for `key` (prevent path traversal).
- `write(scope: str, key: str | None, content: str) -> None`: atomic write (`tmp` + `os.replace`), UTF-8, cap size to 64 KB.
- `compose_for(role: str, project_id: str | None = None) -> str`: combines non-empty Global + Project + Role memory into a clean `## 团队长期记忆与规范` Markdown block (capped cleanly at ~6000 chars).

**Prompt integration (`devflow/prompts.py` + `devflow/pipeline.py`)**:
- Add optional `memory_context: str = ""` parameter (default `""` for 100% backwards compatibility!) to `build_plan_prompt`, `build_dev_prompt`, `build_audit_prompt`, `build_release_prompt`. When non-empty, inject it cleanly into the prompt.
- In `Orchestrator` (`pipeline.py`), instantiate `self.memory = MemoryStore(cfg.memory_dir, cfg.repos_dir)` and pass `memory_context=self.memory.compose_for(role, project_id)` when building prompts for `plan`, `dev`, `audit`, `release`.

### 3. Project & Role Hot-Reload Admin (`devflow/project_admin.py`)
Provide safe atomic YAML management & hot-reload:
- `reload_config_into(orch: Orchestrator, cfg_path: Path) -> AppConfig`:
  - Loads updated `AppConfig` via `load_config(cfg_path)`.
  - Atomically replaces `orch.cfg = new_cfg`, updates `orch.runner.cfg = new_cfg`, and ensures `orch._project_locks` has a `threading.Lock()` for every new `project_id` (preserving existing locks for active projects!).
- `save_project(cfg_path: Path, project_id: str, payload: dict[str, Any]) -> dict[str, Any]`:
  - Validates `project_id` (`^[a-z0-9][a-z0-9_-]{0,48}$`), `repository` (`^[^/\s]+/[^/\s]+$`), `default_branch`, `aliases` (list of strings), `stack`, `description`, `test_commands` (list of argv lists), `deploy` (dict with `type`, defaulting to `{"type": "none"}`).
  - Loads raw YAML, updates `raw["projects"][project_id]`, writes atomically (`tmp` + `os.replace`).
- `delete_project(cfg_path: Path, project_id: str) -> bool`: removes project from `config.yaml` (does not delete local mirror files on disk for safety).
- `save_role_config(cfg_path: Path, role: str, payload: dict[str, Any]) -> dict[str, Any]`:
  - Validates `role in {"supervisor", "dev", "audit", "release"}`, `cli in {"agy", "codex", "claude"}`, `model`, `effort`, `timeout_sec`, `idle_timeout_sec`, `heartbeat_sec`, and `fallback` list.
  - Updates `raw["roles"][role]` atomically in `config.yaml`.
- `probe_github_repo(cfg: AppConfig, repo_input: str) -> dict[str, Any]`:
  - Accepts either `https://github.com/owner/repo(.git)` or `owner/repo`.
  - Runs `gh repo view <owner/repo> --json name,nameWithOwner,description,defaultBranchRef` with `build_subprocess_env(cfg)`.
  - Auto-clones/updates mirror into `cfg.repos_dir / suggested_id` (or inspects cleanly), scans root files (`go.mod`, `Package.swift`, `Makefile`, `pyproject.toml`, `package.json`, `AGENTS.md`) to infer `stack` and suggested `test_commands` (e.g., `Makefile` with `test:` → `[["make", "test"]]`, `go.mod` → `[["go", "test", "-mod=readonly", "./..."]]`, `Package.swift` → `[["swift", "test"]]`, `pyproject.toml` → `[["pytest"]]`, `package.json` with test script → `[["npm", "test"]]`).
  - Returns suggested project config dict for the UI wizard to review/edit before saving!

### 4. SQLite Cron Scheduler (`devflow/store.py` + `devflow/scheduler.py`)
**In `devflow/store.py`**:
Add idempotent tables in `_init_schema()`:
```sql
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    project_id TEXT,
    cron_expr TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'inspect', -- 'inspect' (read-only Feishu report) | 'task' (creates DevFlow task with AWAITING_GO gate)
    prompt TEXT NOT NULL,
    preset TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    last_status TEXT,
    last_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    task_id TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY(schedule_id) REFERENCES schedules(id) ON DELETE CASCADE
);
```
Add clean helper methods on `TaskStore`:
- `list_events(task_id: str, limit: int = 100) -> list[dict[str, Any]]`
- `list_recent_events(limit: int = 300) -> list[dict[str, Any]]`
- `list_schedules() -> list[dict[str, Any]]`
- `get_schedule(schedule_id: str) -> dict[str, Any] | None`
- `upsert_schedule(...) -> dict[str, Any]`
- `delete_schedule(schedule_id: str) -> bool`
- `record_schedule_run(schedule_id: str, status: str, summary: str, task_id: str | None = None) -> int`
- `list_schedule_runs(schedule_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]`

**In `devflow/scheduler.py`**:
- Pure-Python 5-field cron matcher `cron_matches(expr: str, dt: datetime) -> bool` supporting `*`, `*/n`, `a`, `a-b`, `a,b,c`, `a-b/n` (evaluated in local timezone so user enters Beijing time naturally!). Validate cron expressions strictly with `validate_cron(expr: str) -> None`.
- `ScheduleRunner(orch: Orchestrator)`:
  - Background daemon thread waking every 30s, tracking `last_fired_minute: dict[str, str]` (`YYYY-MM-DD HH:MM`) so each enabled schedule fires at most once per matching minute.
  - `run_now(schedule_id: str) -> dict[str, Any]`: runs asynchronously in a daemon thread (or synchronously in tests via `execute_schedule(schedule_id)`):
    - Mode `task`: creates a real DevFlow task via `orch.handle_incoming(IncomingMessage(...))` using `chat_id = orch.cfg.feishu.chat_id` and sends notification to Feishu group (`send_chat` if no root message, or uses returned `message_id` as `root_message_id` so the user can reply `go` in that Feishu thread!).
    - Mode `inspect`: runs `supervisor` read-only (`agy`) against the project's clean mirror to produce a concise report, posts summary to Feishu via `send_chat` (if enabled), and logs the run in `schedule_runs` without creating any worktree or modifying code.

### 5. Embedded Web Console Server (`devflow/web.py`)
Zero-dependency `ThreadingHTTPServer((host, port), Handler)` with daemon thread lifecycle (`start_web_server(orch, scheduler) -> WebServerHandle` with `.stop()` and `.url`).

**REST + SSE API Endpoints**:
- `GET /` & `GET /static/<file>` — serves `devflow/static/{index.html,styles.css,app.js}` (strict filename allowlist; index.html renders a clean LAN login overlay when `auth_required && !authenticated`).
- `GET /api/auth/status` — `{authenticated: bool, auth_required: bool, is_local: bool, lan_urls: list[str]}` (NEVER leaks token!).
- `POST /api/auth/login` — `{token}` validated via `hmac.compare_digest`, sets `Set-Cookie: devflow_session=<signed_or_token_hmac>; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000`.
- `POST /api/auth/logout` — clears cookie.
- `GET /api/overview` — summary counts by status, active tasks, project count, schedule count, model health summary, Feishu/proxy/worktree disk stats, LAN access URLs (`http://<lan-ip>:<port>`).
- `GET /api/tasks?limit=50&status=...&project_id=...` — list tasks (serialized cleanly with `plan`, `last_review`, `user_notes`, `has_plan_md`, `latest_log_file`).
- `POST /api/tasks` — create a new task from Web UI (`{request_text, project_id?, preset?}`): starts planning in background thread via `orch.handle_incoming(...)` (when Feishu is enabled, posts root message to Feishu group via `send_chat` first so the thread exists in Feishu too, or falls back to `web-<uuid>` if Feishu disabled!).
- `GET /api/tasks/<task_id>` — full task detail + `events` + list of log files in `logs/<task_id>/` + `plan_md` content.
- `GET /api/tasks/<task_id>/diff` — runs `git -C <worktree_path> status -sb` + `git diff` (truncated cleanly at 100 KB) if worktree exists.
- `POST /api/tasks/<task_id>/action` — `{action: "go" | "retry" | "cancel" | "reply", text?: str}`: dispatches asynchronously to `orch.handle_incoming(...)` (or `orch.cancel_task` for immediate cancel) so Web UI and Feishu share the exact same state machine!
- `GET /api/tasks/<task_id>/logs/stream?file=<optional>&raw=0|1` — **Server-Sent Events (`text/event-stream`)** lock-free live log tailer!
  - Automatically finds latest `.live.log` for `<task_id>` (or specific `file` validated as basename inside `logs/<task_id>/`).
  - When `raw=0` (default), filters out noisy `codex_otel.log_only` / `codex_otel.trace_safe` startup/telemetry boilerplate while keeping human-readable lines:
    - Model start/resume headers
    - Tool calls (`tool_name=...`), tool outputs, test outputs (`PASSED`/`FAILED`/`pytest`/`swift test`/`go test`)
    - Capacity hits (`Selected model is at capacity`), errors, and assistant text/JSON outputs
  - Streams initial last ~200 filtered lines, then tails appended lines every 0.5s with periodic `: keepalive\n\n` comments; cleanly detects when a newer `.live.log` file appears for the same task and switches to it automatically!
- `GET /api/projects` — list all configured projects + mirror status (`ready`/`missing`, last commit date, worktree count).
- `POST /api/projects/probe` — `{repository}` → runs `probe_github_repo` and returns inferred config.
- `POST /api/projects` & `PUT /api/projects/<pid>` — save project to `config.yaml` + hot-reload into `orch`.
- `DELETE /api/projects/<pid>` — remove project from `config.yaml` + hot-reload.
- `POST /api/projects/<pid>/sync` — runs `ensure_clean_mirror` to fetch latest default branch.
- `GET /api/memory` — returns all 3 layers (`global`, `projects`, `roles`, plus read-only repo `AGENTS.md`).
- `PUT /api/memory` — `{scope, key?, content}` → writes atomically.
- `GET /api/schedules`, `POST /api/schedules`, `PUT /api/schedules/<id>`, `DELETE /api/schedules/<id>`, `POST /api/schedules/<id>/run`, `GET /api/schedules/runs`.
- `GET /api/roles` & `PUT /api/roles/<role>` — inspect & hot-update role model chains/efforts/timeouts in `config.yaml`.
- `GET /api/metrics/models` — aggregates model capacity hits, failovers, resumes, and completion durations by scanning `events` + recent `devflow.log` lines (safe, fast, bounded to last 5000 log lines).
- `POST /api/system/cleanup-worktrees` — prunes stale worktrees belonging to terminal tasks (`DONE`/`CANCELLED`/`FAILED`).

### 6. Clean Modern SPA (`devflow/static/{index.html,styles.css,app.js}`)
Design a crisp, high-craft developer console UI (inspired by Linear / Vercel / Grafana dark-first aesthetic, with Light/Dark theme switch persisted in `localStorage`):
- Left sidebar navigation (5 tabs) + top status bar showing service health (`DevFlow Online`), active task badge, and theme toggle:
  1. **任务看板 (Tasks)** — Kanban columns (`规划中`, `待确认 Plan`, `执行中`, `待介入`, `已完成/已取消`) + List toggle + `+ 新建任务` modal. Clicking any card opens a rich slide-over/detail panel with sub-tabs:
     - **方案 (Plan)** — clean Markdown rendering of `plan.md` (with safe HTML escaping — zero `innerHTML` XSS!) + quick action bar (`批准开工 go`, `提交修订意见`, `继续 retry`, `强停 cancel`).
     - **实时日志 (Live Stream)** — SSE streaming terminal view with `精简模式 / 原始日志` toggle, auto-scroll toggle, and log file selector.
     - **代码变更 (Diff)** — worktree `git status` + colored diff viewer + PR link.
     - **时间线 (Events)** — chronological stage/failover/audit event log.
  2. **项目中心 (Projects)** — Cards for each project + `+ 添加新项目` wizard modal (paste GitHub URL → click "自动探测" → review/edit aliases, stack, test commands, deploy → save & hot-reload) + edit / sync mirror buttons.
  3. **记忆与规范 (Memory)** — Clean 3-tab editor (`全局规范` / `项目记忆 + 仓库 AGENTS.md` / `角色记忆: supervisor, dev, audit, release`) with live save indicator.
  4. **定时任务 (Schedules)** — Table/cards of cron jobs with enable/disable toggle, `立即运行`, `+ 新建定时任务` modal (with common cron presets like 每天 09:00、工作日 10:00、每小时), and recent execution history drawer.
  5. **模型与系统 (Models & System)** — Model capacity/resume/failover stats cards per model, role model-chain editor (edit primary model, effort, timeouts, fallback list, save & hot-reload), plus system health & stale worktree cleanup button.

### 7. CLI Entrypoint Integration (`devflow/main.py`)
- In `cmd_serve`:
  - Start `ScheduleRunner(orch)` background thread.
  - If `cfg.web.enabled`, start `start_web_server(orch, scheduler)` in background daemon thread and log its URL (`http://127.0.0.1:8787`).
- Add `devflow web [--host 0.0.0.0] [--port 8787]` subcommand so the Web Console can also be started/tested standalone without restarting Feishu WebSocket.
- Add `devflow web-token [--rotate]` CLI helper to print (or rotate) the LAN access token stored in `cfg.web_token_path` (`chmod 600`).
- Add `devflow add-project <repo>` CLI helper reusing `probe_github_repo` + `save_project`.

### 8. Tests (`tests/test_web_console.py`)
Write thorough unit & integration tests (all offline/mocked, fast < 2s):
1. `MemoryStore` read/write/compose + path traversal rejection + prompt injection in `prompts.py`.
2. `cron_matches` & `validate_cron` (wildcards, step `*/15`, ranges `9-17`, lists, invalid syntax rejection) + `ScheduleRunner` tick & `execute_schedule` (both `inspect` and `task` modes).
3. `project_admin`: `save_project` / `delete_project` / `save_role_config` atomic writes + `reload_config_into` hot-reload + repo stack/test-command auto-detection.
4. `devflow/web.py`: spin up real `ThreadingHTTPServer(("127.0.0.1", 0), ...)` against temp `state.db` + `config.yaml` and test:
   - Auth flow: when `require_auth_local=True` (simulating LAN client), `/api/overview` returns `401` without cookie/Bearer token; `POST /api/auth/login` with wrong token returns `401`; valid token sets `HttpOnly` cookie and grants access; Bearer header also works.
   - `GET /`, `GET /api/overview`, `GET /api/tasks`, `GET /api/tasks/<id>`, `POST /api/tasks/<id>/action`
   - `GET /api/tasks/<id>/logs/stream` SSE filtered output (verify `codex_otel` noise filtered out and real output kept!)
   - `GET/POST/PUT/DELETE /api/projects`
   - `GET/PUT /api/memory` (and verify path traversal returns 400)
   - `GET/POST/PUT/DELETE /api/schedules`
   - `GET/PUT /api/roles` & `GET /api/metrics/models`
   - Security check: verify NO Feishu App Secret, `.env` value, or `web_token` ever appears in `/api/auth/status`, `/api/overview`, `/api/roles`, or `/api/projects`.
5. Run full test suite: `.venv/bin/pytest -v` (both `tests/test_pipeline.py` AND `tests/test_web_console.py` must pass 100%).
6. Also verify JS syntax (`node --check devflow/static/app.js` if `node` is available).

## Hard Constraints
- Do NOT modify or touch `state.db`, `bots/`, `logs/`, `repos/`, or `worktrees/` outside temp test directories.
- Do NOT restart `local.devflow` or touch any LaunchAgents.
- Keep `devflow` clean, well-typed, readable, and minimal — zero unnecessary dependencies.

#### 6.1 Control Room 设计系统

- 方向：暗色石墨与亮色纸面双主题，琥珀 `signal` 只表示需要人工处理，组件结构参考 shadcn/ui，不引入构建链。
- Token 使用六位 hex。表面用 `--bg`、`--surface-1`、`--surface-2`，文字用 `--text`、`--text-2`，状态用 `--run`、`--ok`、`--danger`、`--idle`。
- 字体通过 `npm pack` 获取 IBM Plex Sans、Sans Condensed、Mono 的 latin woff2，仓库只保留七个字体文件和 `OFL.txt`。更新时重新 pack，只复制 woff2，并必须更改文件名以绕过 immutable 缓存。
- 所有图标由 `app.js` 内联 SVG 提供，界面禁止 emoji。所有浮层、标签页、焦点环、减弱动态效果和键盘操作遵循 Web Interface Guidelines。
