# AI Factory PR #1 — Generic Decoupling, Bot Registry & Workflow API Spec

## Objective
Refactor `AI_Factory` (`devflow`) from a project-specific setup into a **clean, generic, decoupled open-source AI software factory** with standard REST APIs and Web Console UI for managing:
1. **Dynamic Bots** (arbitrary user-defined roles/agents, no longer hardcoded to 4)
2. **Generic Projects + Pluggable Deploy Drivers** (zero project-specific hardcoding)
3. **Declarative Workflow Registry & Orchestration API** (define/edit reusable step chains and bind them to projects)

**100% Backwards Compatibility Requirement**:
- Existing local `config.yaml` (with 4 Feishu bots + `rayctl_ssh` deploy + existing projects) MUST keep working with zero breaking changes.
- All 19 existing tests in `tests/test_pipeline.py` and `tests/test_web_console.py` MUST continue to pass unchanged.

---

## 1. Remove Personal & Project-Specific Hardcoding
1. Delete `scripts/cutover_hermes.sh` (personal legacy migration script).
2. **`devflow/prompts.py`**:
   - Remove all personal / project-specific strings (`唐睿`, `devRyder`, `超严审计 / Sherlock`, `只管发布 / Milo`, `三个项目`, `~/.local/libexec/rayctl`, `rayctl 开发机`).
   - Make prompts generic and bot-aware: accept optional `bot_name: str = ""` and `custom_system_prompt: str = ""` (with safe defaults so existing callers keep working!).
   - In `devflow/pipeline.py`, pass each role's `RoleConfig.display_name` and `RoleConfig.system_prompt` into the prompt builders.
3. **`devflow/main.py` (`cmd_doctor`)**:
   - Remove hardcoded `cfg.projects["rayctl"]`. Instead iterate over all projects in `cfg.projects.values()` whose `deploy.get("type") in {"ssh_artifact", "rayctl_ssh"}` and probe their configured `ssh_host`/`ssh_port` dynamically (skip SSH section cleanly if no project uses SSH deploy).
4. **`config.example.yaml` & `README.md`**:
   - Rewrite `config.example.yaml` and `README.md` cleanly for **AI Factory** (generic bot names `supervisor` / `dev` / `audit` / `release`, generic project example, `workflows:` example, quickstart for LAN Web Console + optional Feishu channel).

---

## 2. Generic Pluggable Deploy Drivers (`devflow/deploy.py`)
Replace `rayctl`-hardcoded deployment logic with a clean driver registry `DEPLOY_DRIVERS`:
1. **`none`**: no remote deployment after merge.
2. **`command`**: run parameterized commands in `repo_dir`:
   - `commands: list[list[str]]` (each arg supports `{sha}`, `{short_sha}`, `{branch}`, `{project_id}` placeholder substitution)
   - optional `env: dict[str, str]`, `timeout_sec: int = 300`, `retry_attempts: int = 1`
   - runs each argv with `subprocess.run(..., shell=False)` (never shell injection!), returns concise summary of executed steps.
3. **`ssh_artifact`**: generic build + SCP + atomic `sudo mv` + SHA256 verify + smoke test:
   - `build_cmd: list[str]` (supports `{output}`, `{sha}`, `{short_sha}` placeholders; e.g. `["go", "build", "-trimpath", "-ldflags=-s -w", "-o", "{output}", "."]`)
   - `build_env: dict[str, str]` (e.g. `{"GOOS": "linux", "GOARCH": "arm64", "CGO_ENABLED": "0"}`)
   - `artifact_name: str` (default: `Path(remote_bin).name`)
   - `ssh_host: str`, `ssh_port: int = 22`, `remote_bin: str`
   - `smoke_cmd: str = ""` (optional command run on remote after atomic install, e.g. `"{remote_bin} --help >/dev/null"`)
   - `retry_attempts: int = 8`
4. **Legacy alias `rayctl_ssh`**: keep thin compatibility translation inside `run_post_merge_deploy` that translates `{type: "rayctl_ssh", ssh_host, ssh_port, remote_bin, goos, goarch}` into `ssh_artifact` parameters and calls `_deploy_ssh_artifact` — zero `rayctl` strings in generic drivers!

---

## 3. Dynamic Bot Registry (`devflow/config.py`, `devflow/memory.py`, `devflow/project_admin.py`, `devflow/web.py`)
1. **Extend `RoleConfig` (`devflow/config.py`)** with optional generic fields (preserving positional compatibility for existing `RoleConfig(...)` calls in tests!):
   ```python
   @dataclass(frozen=True)
   class RoleConfig:
       role: str
       cli: str          # agy | codex | claude
       model: str
       effort: str       # low | medium | high | xhigh | max
       timeout_sec: int = 1200
       idle_timeout_sec: int = 180
       heartbeat_sec: int = 180
       fallback: tuple["RoleConfig", ...] = ()
       name: str = ""
       description: str = ""
       system_prompt: str = ""
       mode: str = "read_only"  # read_only | workspace_write

       @property
       def display_name(self) -> str:
           return self.name or self.role
   ```
   - Parse `name`, `description`, `system_prompt`, `mode` in `load_config()` (defaulting `mode="workspace_write"` for `dev` if omitted, `"read_only"` otherwise).
   - Also parse optional `default_workflow: str = "standard_delivery"` on `ProjectConfig` and `workflows: dict[str, WorkflowConfig] = field(default_factory=dict)` on `AppConfig`.
2. **Dynamic `MemoryStore` (`devflow/memory.py`)**:
   - Remove hardcoded `_ROLES = ("supervisor", "dev", "audit", "release")`.
   - `list_entries(project_ids: Iterable[str], bot_ids: Iterable[str] | None = None) -> dict`:
     - Uses `bot_ids` (all keys of `orch.cfg.roles`) instead of a hardcoded 4-tuple!
     - `compose_for(role: str, project_id: str | None = None)` accepts ANY valid `_KEY` bot ID (`^[a-zA-Z0-9_-]{1,64}$`).
3. **Bot CRUD in `devflow/project_admin.py`**:
   - Replace hardcoded `_ROLES = {"supervisor", "dev", "audit", "release"}` with regex `^[a-z0-9][a-z0-9_-]{0,48}$`!
   - Add `save_bot_config(cfg_path: Path, bot_id: str, payload: dict[str, Any]) -> dict[str, Any]`:
     - Validates `bot_id`, `cli in {"agy", "codex", "claude"}`, `model`, `effort`, `mode in {"read_only", "workspace_write"}`, `name`, `description`, `system_prompt`, `timeout_sec`, `idle_timeout_sec`, `heartbeat_sec`, `fallback`.
     - Optionally updates `raw["feishu"]["bots"][bot_id]` if `feishu_env_file` is supplied (never stores raw secrets in `config.yaml`, only the `.env` file path!).
     - Writes atomically to `raw["roles"][bot_id]`.
   - Add `delete_bot_config(cfg_path: Path, bot_id: str) -> bool`:
     - Refuses to delete `"supervisor"` (core entry bot) with `ValueError`.
     - Refuses to delete a bot currently referenced by any configured workflow step with `ValueError`.
     - Removes from `raw["roles"]` (and `raw["feishu"]["bots"]` if present) atomically.
   - Keep `save_role_config` delegating to `save_bot_config` for full backwards compatibility.
4. **Bot REST API in `devflow/web.py`**:
   - `GET /api/bots` — returns list/dict of all configured bots (including `id`, `name`, `description`, `system_prompt`, `mode`, `cli`, `model`, `effort`, `timeout_sec`, `idle_timeout_sec`, `heartbeat_sec`, `fallback`, `has_feishu_binding: bool`, NEVER leaking secrets!).
   - `POST /api/bots` — create new bot + hot-reload via `reload_config_into`.
   - `PUT /api/bots/<bot_id>` — update bot + hot-reload.
   - `DELETE /api/bots/<bot_id>` — delete bot + hot-reload.
   - Keep `GET /api/roles` and `PUT /api/roles/<role>` working as backwards-compatible endpoints!

---

## 4. Declarative Workflow Registry & Orchestration API (`devflow/workflows.py` + `devflow/web.py`)
Create `devflow/workflows.py`:
- Dataclasses:
  ```python
  VALID_STEP_KINDS = frozenset({
      "agent_readonly",  # read-only planning / review / research
      "agent_code",      # write code in isolated worktree
      "test_gate",       # deterministic project test commands
      "human_gate",      # pause for human approval / input
      "pr_merge",        # SHA-locked PR creation & merge
      "deploy_hook",     # run project deploy driver
  })

  @dataclass(frozen=True)
  class WorkflowStep:
      id: str
      kind: str
      bot_id: str | None = None
      description: str = ""
      max_loops: int = 0
      on_reject: str | None = None

  @dataclass(frozen=True)
  class WorkflowConfig:
      id: str
      name: str
      description: str
      steps: tuple[WorkflowStep, ...]
      builtin: bool = False
  ```
- Provide `default_workflows() -> dict[str, WorkflowConfig]` with 3 clean built-in generic templates:
  1. `standard_delivery`: `plan (agent_readonly, supervisor)` → `approve (human_gate)` → `implement (agent_code, dev)` → `test (test_gate)` → `review (agent_readonly, audit, max_loops=2, on_reject=implement)` → `merge (pr_merge, release)` → `deploy (deploy_hook)`
  2. `quick_fix`: `implement (agent_code, dev)` → `test (test_gate)` → `merge (pr_merge, release)` → `deploy (deploy_hook)`
  3. `readonly_audit`: `analyze (agent_readonly, supervisor)` → `review (agent_readonly, audit)`
- Provide `load_workflows(raw_workflows: dict | None) -> dict[str, WorkflowConfig]` (merges built-ins with user-defined workflows from `config.yaml`).
- Provide `validate_workflow_payload(wf_id, payload, known_bot_ids)` and `save_workflow(cfg_path, wf_id, payload, known_bot_ids)` & `delete_workflow(cfg_path, wf_id)` (cannot delete built-in templates unless custom override, validates step IDs, step kinds, `bot_id` existence for agent steps, and `on_reject` references an existing step ID!).
- Add REST API in `devflow/web.py`:
  - `GET /api/workflows` — returns all workflows (built-in + custom) with serialized `steps`.
  - `POST /api/workflows` — create custom workflow + hot-reload.
  - `PUT /api/workflows/<wf_id>` — update/override workflow + hot-reload.
  - `DELETE /api/workflows/<wf_id>` — delete custom workflow + hot-reload.
- Update `save_project` & `/api/projects` to persist and expose optional `default_workflow` (default `"standard_delivery"`).

---

## 5. Web Console UI Updates (`devflow/static/{index.html,styles.css,app.js}`)
Enhance the existing clean multi-line SPA (do NOT regress or minify existing functionality!):
1. Add navigation tabs so sidebar has:
   - `📋 任务看板` (`tasks`)
   - `📦 项目中心` (`projects` — add `默认工作流` dropdown in project card & modal)
   - `🤖 Bot 中心` (`bots` — cards for every configured Bot + **`+ 添加 Bot`** modal + edit/delete custom bots + model/effort/fallback/mode/system_prompt editor)
   - `🔀 工作流编排` (`workflows` — visual step pipeline cards `step1 → step2 → step3` + **`+ 新建工作流`** / edit modal with dynamic step rows: step ID, kind dropdown, assigned Bot dropdown, max_loops, on_reject + save & hot-reload)
   - `🧠 记忆与规范` (`memory` — automatically lists ALL dynamic bots from `/api/memory`!)
   - `⏰ 定时任务` (`schedules`)
   - `📊 指标与系统` (`models` — model capacity/resume/failover metrics + system health + cleanup worktrees)
2. Keep `node --check devflow/static/app.js` 100% clean and escape all dynamic HTML via `esc()`.

---

## 6. Verification & Tests (`tests/test_generic_factory.py`)
Write comprehensive offline tests verifying:
1. Generic deploy drivers (`none`, `command` with `{sha}`/`{branch}` substitution, `ssh_artifact` mocked build+scp+ssh+sha256, and legacy `rayctl_ssh` compatibility).
2. Dynamic Bot Registry (`POST/GET/PUT/DELETE /api/bots`): add custom `security_bot`, verify hot-reload into `orch.cfg.roles`, verify `/api/memory` immediately includes `security_bot` and `PUT /api/memory` works for it, verify deleting `supervisor` returns 400, verify deleting a bot referenced by a workflow returns 400, verify deleting unused `security_bot` succeeds.
3. Workflow Registry (`GET/POST/PUT/DELETE /api/workflows`): verify 3 built-in templates exist, create custom workflow with custom bot, verify invalid `kind` / unknown `bot_id` / invalid `on_reject` return 400, update & delete custom workflow, verify `ProjectConfig.default_workflow` persists & hot-reloads.
4. Decoupling guard test: assert `devflow/prompts.py` and `devflow/main.py` contain zero hardcoded `唐睿`, `devRyder`, `超严审计`, `只管发布`, or `rayctl` strings.
5. Run full `.venv/bin/pytest -v` (all tests in `test_pipeline.py`, `test_web_console.py`, and `test_generic_factory.py` must pass 100%) and `node --check devflow/static/app.js`.
