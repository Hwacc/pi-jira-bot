# Pi Jira Bot

> Jira 自动化助手，面向 Pi + Magpie Library（Windows Task Scheduler 调度，patched pi-qqbot 投递 QQ）。

## 功能

| 功能 | 触发方式 | 说明 |
|------|---------|------|
| Bug 日报 | Windows 计划任务（默认工作日 09:00，周末不触发） | 写入 pi-qqbot proactive 目录，由 Pi 执行 `jira-bug-digest` skill |
| Bug 分析 | `/jira-analyze KEY` | 分析难度/工时/根因，回帖 Jira |
| 自动修复 | `/fix KEY` / 编号 | worktree → Fix Agent → Review Gate → push → Bitbucket PR |
| PR 合入/拒绝反馈 | Bitbucket Webhook | Tunnel → adapter → pi-qqbot proactive → Jira 评论 + QQ；合入成功后删除 `fix/<KEY>` 本地分支、残留 worktree、远端分支 |
| 工程化 | — | 技能分发到 Magpie Library，统一由 Pi/其他 agent 复用 |

## 架构

```
Hwacc/pi-jira-bot
  ├─ skills/           → 安装到 Magpie Library（jira-analyze / jira-bug-digest / jira-fix / ...）
  ├─ config/           → 本机配置复制到 ~/.pi/jira-bot/config/
  ├─ service/          → cloudflared + bitbucket adapter 独立守护进程
  └─ windows/          → Windows Task Scheduler 安装脚本（日报 + service）

Jira/PR 数据流：
  Bitbucket → Cloudflare Tunnel → bitbucket_adapter(8787)
    → ~/.pi/qqbot/state/proactive/*.json → pi-qqbot 发起 Pi turn
    → Jira comment + QQ reply
```

## 安装

前置：Magpie（含 `magpie` CLI）、Pi（Node.js ≥ 22）、Pi 包已按 `Hwacc/pi-company-migration` 安装；`pi-qqbot` 使用 patched fork（`pi-qqbot-magpie`）。

### 1) 安装 skills 到 Magpie Library 并生成本机配置

```powershell
python install.py
# 可选：
python install.py --agents pi,claude,copilot,cursor,grok --skip-tasks
```

安装脚本会：
1. 把 `skills/*` 暂存到 `~/.agents/skills/`，通过 `magpie library skill hand-over` 纳入 Magpie Library 并分配 agents，然后 `magpie library sync`；
2. 创建 `~/.pi/jira-bot/config/`（`repos.json`、`repo-scope.json`，已存在则保留）；
3. 复制 `.env.template` 到 `~/.pi/jira-bot/.env.template`；
4. 在 Windows 上注册日报计划任务 `JiraBot-Digest`，并在用户启动文件夹创建 `pi-jira-bot-service.vbs`（登录后拉起 cloudflared + adapter，无需管理员权限）；可用 `--skip-tasks` 跳过。

### 2) 配置凭证（不要提交）

复制 `~/.pi/jira-bot/.env.template` 为 `~/.pi/jira-bot/.env` 并填入 Jira / Bitbucket / Cloudflare 凭证。
所有脚本会从 `~/.pi/jira-bot/.env` 自动加载环境变量；也可以设置 `PI_JIRA_BOT_HOME` 指向其他目录。

### 3) 配置本机 repo 映射

```powershell
Copy-Item ~/.pi/jira-bot/config/repos.template.json ~/.pi/jira-bot/config/repos.json
# 编辑 ~/.pi/jira-bot/config/repos.json
```

### 4) QQ Bot 与 Webhook

- QQ 网关：按 `Hwacc/pi-company-migration` 安装 patched `pi-qqbot-magpie` 并配置 `~/.pi/qqbot/pi-qqbot.json`（AppSecret 用 DPAPI 存储）。
- Bitbucket Webhook 拓扑与配置见 [webhook/README.md](webhook/README.md)。
- 日报计划任务：`windows/install-tasks.ps1` 默认在工作日（周一至周五）09:00 向 `~/.pi/qqbot/state/proactive/` 写入触发消息，周末不触发；如未安装 pi-qqbot 或需要改时间，在任务计划程序里调整 `JiraBot-Digest`。登录自启使用 Startup 文件夹里的 `pi-jira-bot-service.vbs`（`run-service.ps1`）。

### 5) 验证

```powershell
python -m py_compile skills/jira-analyze/scripts/jira_analyze.py
magpie library
python webhook/bitbucket_adapter.py --help
# 查看计划任务
Get-ScheduledTask -TaskName "JiraBot-*" | Select-Object TaskName,State
```

## 目录结构

```
pi-jira-bot/
├── README.md
├── VERSION
├── install.py / install.sh      # Pi + Magpie 安装入口
├── config/
│   ├── env.template             # 环境变量模板
│   ├── repos.template.json      # Ticket → 仓库映射模板
│   └── repo-scope.template.json
├── skills/
│   ├── jira-analyze/
│   ├── jira-bug-digest/
│   ├── jira-fix/
│   ├── jira-code-fix/
│   ├── jira-bot-engineering/
│   └── repo-scope/
├── webhook/
│   ├── bitbucket_adapter.py     # 验签/幂等 → pi-qqbot proactive
│   └── README.md
├── service/
│   └── cloudflared-tunnel.py    # cloudflared + adapter 守护
└── windows/
    ├── digest-prompt.txt
    ├── run-digest.ps1
    ├── run-service.ps1
    └── install-tasks.ps1
```

## 环境变量

| 变量 | 说明 |
|---|---|
| `PI_JIRA_BOT_HOME` | 本机配置/状态目录，默认 `~/.pi/jira-bot` |
| `JIRA_USER_EMAIL` / `JIRA_API_TOKEN` / `JIRA_CLOUD_ID` | Jira API 凭据 |
| `JIRA_SITE_URL` / `JIRA_ASSIGNEE` / `JIRA_USER_DISPLAY` | Jira 日报可选覆盖 |
| `BITBUCKET_USERNAME` / `BITBUCKET_APP_PASSWORD` | `/fix` 建 PR 用 |
| `BITBUCKET_WEBHOOK_SECRET` | Bitbucket Webhook HMAC 验签 |
| `PI_QQBOT_PROACTIVE_DIR` | pi-qqbot 主动触发目录，默认 `~/.pi/qqbot/state/proactive` |
| `PI_QQBOT_PEER` | 可选，`c2c:<openid>`；默认用 pi-qqbot 配置里的 `allow[0]` |
| `ADAPTER_HOST` / `ADAPTER_PORT` | 适配层监听地址，默认 `127.0.0.1:8787` |
| `ADAPTER_PI_RETRIES` / `ADAPTER_RETRY_BACKOFF_SEC` | 转发重试 |
| `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID` | Cloudflare Pages 日报部署 |

## 说明

- 旧的 `hermes-jira-bot` 仓库保留历史；本仓库为 Pi 版本，运行期不再依赖 Hermes。
- Cloudflare Pages 项目名仍沿用 `hermes-jira-bot` 以保持既有日报 URL 不变（可在 `jira_report.py` 中修改并重新部署）。
- Jira 评论中的机器标记 `[Hermes Review Fail]` 保留读取兼容，避免已有 in-flight 工单无法识别。
