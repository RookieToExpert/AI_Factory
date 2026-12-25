# AGENTS.md — AI Factory / DevFlow 工程规范与架构导览

## 1. 项目定位
**AI Factory（包名 `devflow`）** 是一个**完全通用、项目解耦、零外部重依赖**的多 CLI 自动化研发编排器 + 局域网 Web 总控台：
- 支持通过配置与 REST API 动态托管任意 Git 仓库、自定义 Bot（`agy` / `codex` / `claude`）和声明式工作流（`standard_delivery` / `quick_fix` / `readonly_audit` 及自定义流程）。
- 以确定性 Python 状态机驱动 **Plan → 人工确认 → 隔离 Worktree 开发 → 编排器独立测试 → 独立 Audit 审查（含反敷衍与反回退红线） → Release 独立自适应实测验收 → SHA 锁定 PR 合并与可插拔部署**。
- 面向**公开开源仓库**（`RookieToExpert/AI_Factory`）：严禁写入任何个人路径、真实姓名、企业域名、内网 IP、飞书 ID、密钥或特定业务项目的硬编码。

## 2. 目录与模块地图
```text
devflow/
├── main.py           # CLI 入口：serve / web / web-token / add-project / doctor / init-repos / status / run
├── config.py         # YAML 配置加载（AppConfig / ProjectConfig / RoleConfig / WebConfig / FeishuConfig）
├── config_io.py      # 带进程/文件锁、唯一临时文件、权限保留与预校验的原子配置事务层
├── store.py          # SQLite 单一事实源（tasks / events / schedules / schedule_runs，含幂等迁移）
├── pipeline.py       # 确定性状态机 Orchestrator（含熔断、单调 dev_round、Fail-Fast 测试反馈、per-project 锁）
├── prompts.py        # 结构化 JSON Schema 与 Prompt 构造（含智能 Audit Diff 预算与收敛纪律）
├── runners.py        # 多 CLI 执行器（codex/agy/claude、满载步进退避续跑、宿主机能力探测）
├── git_ops.py        # 干净镜像、隔离 Worktree、bootstrap_worktree、基线预检、独立测试、SHA 锁定合并
├── deploy.py         # 通用发布驱动（none / command / ssh_artifact）
├── feishu.py         # 飞书单 WebSocket（supervisor）+ Card 2.0 Markdown 卡片群话题通知与 @角色解析
├── web.py            # 零依赖 ThreadingHTTPServer REST API + SSE 实时日志流 + 局域网令牌认证 + 模型统计
├── project_admin.py  # 项目/Bot 配置校验、原子写回、热重载与 GitHub 自动探测
├── workflows.py      # 声明式工作流注册、校验与持久化
├── memory.py         # 三层透明 Markdown 记忆（global / project / role）与仓库 AGENTS.md 只读展示
├── scheduler.py      # SQLite 轻量 Cron 调度器（inspect / task）
├── dns_fallback.py   # 动态解析 /etc/resolv.conf 与 DEVFLOW_DNS_SERVERS 的 DNS 兜底
└── static/
    ├── index.html    # Web 总控台单页壳
    ├── styles.css    # 响应式深/浅主题样式
    └── app.js        # 原生 Vanilla JS SPA（零构建、零外部打包依赖，支持 URL 深链 ?task=&sub=）
```

## 3. 核心设计红线（修改前必读）
1. **保持零构建、低依赖**：
   - 后端仅依赖 Python 标准库 + `PyYAML` + `lark-oapi`；不要随意引入重框架（如 FastAPI/Django/Redis）。
   - 前端 `devflow/static/` 默认保持**纯原生 HTML/CSS/JS（无需 npm build 即可由 `web.py` 直接静态托管）**；如需升级视觉与组件，必须确保 `web.py` 直接可提供全部静态资源，不破坏无外网/局域网打开体验，且 `app.js` 必须通过 `node --check devflow/static/app.js`。
2. **公开仓库零泄露**：
   - 绝不提交 `config.yaml`、`bots/`、`state.db*`、`logs/`、`repos/`、`worktrees/`、`memory/`。
   - 绝不硬编码特定宿主机 IP、本地绝对路径、飞书群/用户 ID、个人项目名或公司内网地址。
3. **API 与数据向后兼容**：
   - 新增配置字段、函数参数和 SQLite 列必须带默认值并做幂等迁移，避免破坏既有部署或测试。
   - 所有文件系统操作（`shared_links`、`memory`、日志查看、worktree 清理）必须严格校验路径边界，防止 `..` 路径穿越。
   - 任何 API 返回不得泄露密钥、Token 或敏感环境变量。
4. **安全与状态机纪律**：
   - 严禁触碰运行中的 `state.db`、`config.yaml` 或在开发/测试阶段重启宿主机 `LaunchAgent`。
   - 前端渲染任何来自任务、日志、Plan、Diff 或用户输入的内容前必须先做 HTML 转义（`esc()`），严禁 XSS。

## 4. Web 控制台前端定位与审美约束
- 产品定位：**面向工程研发的局域网任务与多 Agent 总控台**（侧栏导航 + 看板/列表 + 右侧详情抽屉 + 实时日志终端 + Diff + 项目/Bot/工作流/记忆/定时/模型管理），不是营销落地页。
- 设计原则：
  - 克制、清晰、高信息密度与层级分明的排版；避免花哨落地页动效或廉价“通用 AI 紫蓝模板感”。
  - 同时兼容深色（默认）与浅色主题（`body.light`），并保持移动端/窄屏响应式可用。
  - 所有现有路由与交互契约不可破坏：`/?task=<id>&sub=<plan|logs|diff|events>` 深链、登录态遮罩、SSE 实时日志、抽屉操作（`go`/`retry`/`reply`/`cancel`）、项目预检、Bot/工作流/记忆/定时 CRUD、模型统计表。

## 5. 本地验证命令
```bash
# 运行全部离线单元测试（无需外网/飞书/GitHub）
pytest -v
# 或指定虚拟环境：.venv/bin/pytest -v

# 检查前端 JS 语法
node --check devflow/static/app.js

# 检查补丁与空白格式
git diff --check
```
- 所有新增功能必须补充全离线单元测试（放到 `tests/` 下，使用 `tmp_path` 与 mock/fake，不依赖外网或真实 CLI）。
