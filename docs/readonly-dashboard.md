# 只读看板快照部署指南（Cloudflare Pages + Access）

本文档说明如何将运行 DevFlow 的宿主机上的任务状态、执行方案与复核意见定时导出为**只读静态快照**，并安全部署到受 Cloudflare Access 保护的 `*.pages.dev`，方便在手机或外出时随时查看进度。

> **只读边界**：该页面不发任何网络请求（`connect-src 'none'`），不提供任何写操作按钮。所有操作（`go` / `cancel` / `reply` / `retry`）仍请通过飞书或本地 Web 控制台完成。

## 数据导出边界

### 导出了什么
- **概览计数与截断信息**：按任务状态汇总的全库 `counts`、`total_tasks`、`exported_tasks`、`truncated`，以及模型健康计数 `model_health`（仅含整数计数）。
- **项目基础信息**：仅保留 `id`、`label`、`repository`、`default_branch`。
- **任务列表（待处理优先，默认上限 200 条）**：优先全量导出所有非终态及待处理任务（含 `QUEUED`、`PLANNING`、`DEVELOPING`、`AUDITING`、`RELEASING`、`AWAITING_GO`、`AWAITING_RELEASE`、`NEEDS_USER`），剩余配额填充已结束任务（`RELEASE_FAILED` 优先保留），防止老待办被历史终态任务挤出。白名单包含 `id`、`project_id`、`status`、`title`、`request_text`、`preset`、`tier`、`tier_reason`、`tier_source`、`issue_number`、`issue_url`（仅保留合法 `http`/`https`）、`created_at`、`updated_at`、`pr_number`、`pr_url`、`rework_count`、`dev_round`、`last_question`、`error_message`（截断至 2000 字）、精简脱敏后的 `release_status`/`release_recipe`/`release_verify_passed`/`release_summary`（不导出原始 `release_result_json`）、只读批量汇总的 `token_summary`（`total_tokens`/`non_cached_tokens`/`has_estimated`，绝不触发日志回填写库）、`plan.md` 全文（截断至 60KB）、`plan` 的 `title`/`summary`/`_review`（交叉复核意见）、最近 50 条事件摘要（`stage`/`kind`/`summary`/`created_at`）。
- **强制脱敏**：导出前会对所有字符串执行脱敏，替换常见密钥形态（`sk-...`、`ghp_`/`github_pat_`、`xoxb-`/`xoxp-`、`AKIA...`、PEM 私钥块、`token`/`secret`/`password`/`api_key` 键值对）为 `[REDACTED]`，将运行用户的 home 目录绝对路径替换为 `~`，对发布摘要中的宿主机本地绝对路径替换为 `[PATH]`；同时对 `</` 做 `<\/` 转义防止脚本注入。
- **只读与目录保护**：以 SQLite 只读模式（`mode=ro` + `PRAGMA query_only=ON`）读取 `state.db`，绝不写入或触发迁移；`export-static` 在替换输出目录前会拦截符号链接目录及包含无关文件/子目录的非空目录。

### 刻意不导出什么
- 代码 `diff`、`*.log` / `*.live.log` 运行日志原文、`release_result_json` 原文
- `config.yaml` 原文及项目的 `test_commands`、`setup_commands`、`deploy`、`shared_links`
- `worktree_path`、`branch_name`、`base_sha`、`head_sha` 及任何本地绝对路径
- 环境变量、`memory/` 记忆内容
- 飞书 `chat_id`、`owner_open_id`、`root_message_id`、`thread_id`
- `events.payload_json` 与 `user_notes` 之外的原始消息 ID

### 静态资源哈希、无变化跳过与失败重试
- 导出器分别计算纯业务数据摘要 `snapshot_version` 与包含 `_headers`/`favicon.svg`/`index.html`/`readonly.css`/`readonly.js` 内容哈希的 `bundle_version`。仅修改前端静态资源或 `_headers` 也会触发重新生成。
- 当输出目录已有的 `bundle_version` 与 5 个静态资源实际文件哈希均一致时，`export-static` 不改写文件并以退出码 `3` 结束。
- `scripts/publish_pages.sh` 在输出目录之外独立维护状态文件 `DEVFLOW_PAGES_STATE`（默认 `$DEVFLOW_DIR/.pages-last-deployed`），仅在 Wrangler 部署成功后原子更新。若上次 `curl` 或 Wrangler 部署失败，下次即便 `export-static` 返回 `3` 也会自动继续校验并重试部署。

---

## 部署步骤

以下示例使用占位项目名 `devflow-board-example`、占位域名 `devflow-board-example.pages.dev` 与占位邮箱 `you@example.com`，请替换为你的实际值。

### 1. 创建 Cloudflare Pages 项目
在 Cloudflare 控制台创建一个 Direct Upload 模式的 Pages 项目，或使用 Wrangler CLI：

```bash
npx --yes wrangler@3 pages project create devflow-board-example --production-branch main
```

在 Cloudflare 后台生成一张仅具备 **Cloudflare Pages: Edit** 权限的 API Token，并记录你的 Account ID。

### 2. 准备环境变量文件（权限必须为 600）
创建 `~/dev/devflow/bots/pages.env`（也可通过 `DEVFLOW_PAGES_ENV` 指定其他路径）：

```bash
mkdir -p ~/dev/devflow/bots
cat > ~/dev/devflow/bots/pages.env <<'EOF'
PAGES_PROJECT=devflow-board-example
PAGES_HOST=devflow-board-example.pages.dev
CLOUDFLARE_API_TOKEN=replace-with-your-cloudflare-pages-token
CLOUDFLARE_ACCOUNT_ID=replace-with-your-cloudflare-account-id
EOF
chmod 600 ~/dev/devflow/bots/pages.env
```

> 发布脚本会严格校验环境文件权限必须为 `600`，权限不符将直接拒绝运行。

### 3. 首次部署空占位快照（`--first-deploy --empty`）
在配置 Cloudflare Access 之前，站点可能短暂可公开访问。首次部署**必须**使用 `--first-deploy --empty`，只推送不含任何任务与项目的空占位快照，确保零数据泄露：

```bash
bash scripts/publish_pages.sh --first-deploy --empty
```

脚本会校验生成的 `data.js` 确实为空快照后再执行部署。

### 4. 配置 Cloudflare Zero Trust Access 保护
1. 登录 Cloudflare Zero Trust 控制台 → **Access** → **Applications** → **Add an application** → 选择 **Self-hosted**。
2. Application domain 填写 `devflow-board-example.pages.dev`（不要填写通配符以外的其他未保护子域）。
3. 创建 Allow 策略，仅放行你自己的登录邮箱（例如 Include → Emails → `you@example.com`）。
4. 保存并启用应用。

### 5. 验证未登录访问返回 302/303 至 `cloudflareaccess.com`
在终端执行（无 cookie）：

```bash
curl -q --silent --show-error --max-time 20 --output /dev/null \
  --write-out '%{http_code} %{redirect_url}\n' \
  "https://devflow-board-example.pages.dev/"
```

确认输出类似：

```text
302 https://your-team.cloudflareaccess.com/cdn-cgi/access/login/...
```

### 6. 执行首次正式快照部署
Access 验证通过后，去掉 `--first-deploy` 运行正式发布：

```bash
bash scripts/publish_pages.sh
```

脚本每次部署前都会自动执行：
1. 调用 `python -m devflow.main export-static --out ~/dev/devflow/pages-dist`；若快照无变化（退出码 3）直接跳过。
2. 校验输出目录仅包含预期文件清单（`_headers`、`data.js`、`favicon.svg`、`index.html`、`readonly.css`、`readonly.js`）及 `_headers` 安全头。
3. 探测 `https://${PAGES_HOST}/`，若未返回重定向到 `*.cloudflareaccess.com` 的 `302`/`303`，立即拒绝部署，防止 Access 意外关闭时发生数据暴露。

再次立即执行 `bash scripts/publish_pages.sh`，应看到输出 `快照无变化` 且不触发部署。

### 7. 安装定时发布 LaunchAgent（macOS）
安装每 300 秒同步一次的 LaunchAgent（日志输出到 `~/dev/devflow/logs/pages.stdout.log` 与 `pages.stderr.log`）：

```bash
bash scripts/install_pages_launchd.sh
```

如需自定义目录，可在执行前设置 `DEVFLOW_DIR`：

```bash
DEVFLOW_DIR="$HOME/dev/devflow" bash scripts/install_pages_launchd.sh
```
