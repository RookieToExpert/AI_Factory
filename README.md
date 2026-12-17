# AI Factory

AI Factory 是一个通用、可配置的 AI 软件工厂。它通过 Bot 注册中心、项目配置、可插拔部署驱动和声明式工作流，将规划、编码、测试、审查、合并与部署编排为可审计的流水线。

## 快速开始

```bash
cp config.example.yaml config.yaml
.venv/bin/python -m devflow.main web --host 0.0.0.0 --port 8787
```

打开终端输出的局域网地址即可使用 Web Console。需要保护局域网访问时运行 `devflow web-token` 并在配置中启用 `require_auth_local`。Feishu 通道是可选的，在 `feishu.bots` 中为需要的 Bot 配置环境文件即可。

若通过自定义域名或反向代理访问 Web Console，请将该访问地址加入 `web.public_url`，或在 `web.allowed_origins` / `web.allowed_hosts` 中放行对应源与主机名（默认仅放行 `localhost`、`127.0.0.1`、`::1` 及 IP 字面量，以防跨站请求与 DNS rebinding）。

## 配置模型

- `roles` 定义任意数量的 Bot，可设置 CLI、模型、能力模式、回退模型（限流时按额度池拉黑：`agy` 中 `gemini-*` 与 `claude-*/gpt-*` 分属独立池，其他 CLI 按 CLI 分池，同池跳过、跨池继续回退）和系统提示词。
- `projects` 定义仓库、测试命令、默认工作流和部署驱动。
- `workflows` 定义由 agent、测试、人审、合并和部署步骤组成的可复用链路。
- `pipeline` 控制审批、分诊、分档与复核：启用交叉复核需同时配置 `plan_review: true` 与 `plan_reviewer` 角色；启用分诊需 `triage: true` 与 `triage` 角色；`pipeline.tiers` 可按 S/M/L 覆盖 `supervisor_*`、`dev_effort`、`audit_cli|model|effort|mode`、`release_model|effort` 与 `plan_review`（默认仅 L 档执行方案复核）；`pipeline.escalation` 控制开发后自动升档阈值，默认通过 `test_path_globs` 排除测试文件（敏感路径仍对全部文件生效），且 `escalated_effort_preset` 默认为 `null`（自动升至 L 时沿用任务原 preset 而不切 `heavy`）。
- `none`、`command`、`ssh_artifact`、`github_workflow` 提供无部署、命令部署、通用构建上传部署以及 GitHub Actions 发布编排能力。

## 发布方案（Release Recipes）

每个项目可以在 `projects.<id>.release` 下登记多个命名发布方案（`recipes`）与默认方案（`default`）：

- **向后兼容**：仅配置旧版 `deploy:` 的项目会自动映射为 `release: {default: legacy, recipes: {legacy: <原 deploy>}}`，既有行为与部署流程完全不变；同时存在时以 `release` 为唯一权威配置，且旧表单/API 仅提交 `deploy` 时不会覆盖已有 `release.recipes`。
- **方案类型**：支持 `none`（只合并）、`command`、`ssh_artifact`、`rayctl_ssh` 与 `github_workflow`。每个方案的 `health_checks` 与 `reload_when_idle_cmd` 严格绑定到本次实际执行的方案，选择 `merge_only` 或跳过发布时绝不会误触默认方案的健康检查或空闲重载。
- **`github_workflow` 驱动**：默认以 `--ref <default_branch>` 调用 `gh workflow run`；建议在 workflow 中声明提交 SHA 输入并配置 `sha_input`（如 `sha_input: sha`）锁定本次合并提交。未配置 `sha_input` 时，编排器会强制校验定位到的 run `headSha == merged_sha`，不一致即拦截中止以防发错版本。运行完成后可按 `verify.release_assets`（`gh release view`）与 `verify.artifacts`（`gh api .../artifacts`）自动核验产物。
- **三端自然语言发布说明**：在飞书消息（如 `发布：使用 github_release 打 1.2.0`）、GitHub Issue 正文（支持 `发布：…` / `Release: …` / `## 发布` 段落，自动跳过 fenced 代码块）或 Web 新建任务弹窗的「发布方式」中填写发布诉求后，规划阶段会产出结构化 `release_plan` 并做确定性参数校验（缺必填参、正则/类型/枚举不符、多余参数、`confidence="low"` 或未登记 recipe 均会暂停 `NEEDS_USER` 追问，绝不瞎猜或由模型编造可执行命令）。若在方案确认阶段回复「这次不发了」或「只合并」，将切换为 `trigger: "none"`。
- **不可撤回保护、并发防重与失败重试**：标记 `irreversible: true` 的方案（如公开 GitHub Release）默认强制 `trigger: "manual"`（除非显式配置 `allow_after_merge: true`）。代码锁定 SHA 合并后会立即释放项目合并锁，进入 `AWAITING_RELEASE`（「待发布」），待负责人在飞书回复 `release` 或在 Web 控制台点击「执行发布」后通过原子 CAS 抢占与项目级发布锁执行（并发重复触发绝不重复执行）。若发布或产物核验失败，任务记为 `RELEASE_FAILED`（「发布失败」，**不回滚已合并代码**、禁止 Issue 重同步），排查后可直接回复 `release` 或点击「重试发布」原地重试。

## 常用命令

```bash
.venv/bin/python -m devflow.main doctor
.venv/bin/python -m devflow.main init-repos
.venv/bin/python -m devflow.main status
.venv/bin/pytest -v
```

所有 Bot 和工作流也可以从 Web Console 的 Bot 中心与工作流编排页面动态维护，保存后立即热重载。

如需在手机上远程查看任务进度与方案，可参考 [只读看板快照部署指南（Cloudflare Pages + Access）](docs/readonly-dashboard.md)。
