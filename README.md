# DevFlow

极简确定性多 CLI 研发流水线（Antigravity + Codex + 可随时切 Claude），飞书多 Bot 分角色播报。

## 架构概览
- **总指挥 (`supervisor`)**：`agy` (`gemini-4-neon-high`, `high`) — 唯一持飞书 WebSocket 长连接，只读分析架构并生成结构化 Plan。
- **开发 (`devRyder`)**：`codex` (`gpt-6.2-astra`, `medium`) — 在独立 `git worktree` 开发、由编排器独立跑测试并提 PR。
- **审核 (`超严审计`)**：`codex` (`gpt-6.2-sol`, `high`) — 审查 Plan + 真实 Diff + 独立实测日志，最多打回 2 轮。
- **发布 (`只管发布`)**：`codex` (`gpt-6.1-terra`, `low`) — 核验通过后 `--match-head-commit` 锁 SHA 合并到 `main`；`rayctl` 自动交叉编译 `linux/arm64` 并原子替换开发机 `/usr/local/bin/rayctl`。

## 飞书日常用法
1. **提需求**：在群里 `@supervisor <项目名 + 需求>`（可加 `#heavy` 升档或 `#fast` 降档）。
2. **确认方案**：总指挥在话题（Thread）里发 Plan 后，回复 **`go`** 开工；直接回复修改意见可重出 Plan。
3. **遇到阻塞**：若任意阶段进入 `NEEDS_USER`（0 Token 挂起），在话题里回复你的决定即可从断点继续。
4. **随时急停**：在话题里回复 **`stop`** 或 **`cancel`**，立即强杀子进程并清理 worktree。
5. **查状态**：`@supervisor status` 或 `@supervisor help`。

## 本地常用命令
```bash
cd ~/dev/devflow
.venv/bin/python -m devflow.main doctor       # 体检（CLI / 4 Bot / GitHub / SSH / 镜像）
.venv/bin/python -m devflow.main status       # 查看最近任务
.venv/bin/python -m devflow.main init-repos   # 刷新三个干净仓库镜像
.venv/bin/python -m devflow.main run "rayctl: ..."  # 纯本地终端联调（不发飞书）
.venv/bin/python -m pytest -v                 # 跑状态机与 6 道熔断单测
```

## 切换某角色到 Claude Code（以后装好 `claude` 后）
只需修改 `config.yaml` 中对应角色的 `cli: claude`、`model` 和 `effort`，然后重启 LaunchAgent：
```bash
launchctl kickstart -k gui/$(id -u)/local.devflow
```

## 回滚旧 Hermes 工程 Gateway
被停用的 5 个 plist 备份在 `~/.hermes/disabled-launchagents/`，移回 `~/Library/LaunchAgents/` 并 `launchctl bootstrap` 即可恢复。`fresh`（火箭呆呆）和 `magpie` 全程未受影响。
