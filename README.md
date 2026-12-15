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

- `roles` 定义任意数量的 Bot，可设置 CLI、模型、能力模式、回退模型和系统提示词。
- `projects` 定义仓库、测试命令、默认工作流和部署驱动。
- `workflows` 定义由 agent、测试、人审、合并和部署步骤组成的可复用链路。
- `pipeline` 控制审批、分诊与复核：启用交叉复核需同时配置 `plan_review: true` 与 `plan_reviewer` 角色；启用分诊需 `triage: true` 与 `triage` 角色；按默认分档，交叉复核只在 L 档执行，可用 `pipeline.tiers.M.plan_review: true` 让 M 档也复核。
- `none`、`command`、`ssh_artifact` 提供无部署、命令部署和通用构建上传部署能力。

## 常用命令

```bash
.venv/bin/python -m devflow.main doctor
.venv/bin/python -m devflow.main init-repos
.venv/bin/python -m devflow.main status
.venv/bin/pytest -v
```

所有 Bot 和工作流也可以从 Web Console 的 Bot 中心与工作流编排页面动态维护，保存后立即热重载。

如需在手机上远程查看任务进度与方案，可参考 [只读看板快照部署指南（Cloudflare Pages + Access）](docs/readonly-dashboard.md)。
