# Bitbucket Webhook 薄适配层

接收 Bitbucket Cloud：

| 事件 | `X-Event-Key` | 语义 |
|------|---------------|------|
| PR 合入 | `pullrequest:fulfilled` | bitbucket_pr_fulfilled |
| PR 拒绝 | `pullrequest:rejected` | bitbucket_pr_rejected |

## 拓扑

```
Bitbucket Cloud
    │  POST https://<tunnel-host>/bitbucket
    ▼
cloudflared tunnel
    │  → http://127.0.0.1:8787
    ▼
bitbucket_adapter.py              ← 验签 / 解析 KEY / 幂等 / 重试
    │  写入 ~/.pi/qqbot/state/proactive/jira-bot-*.json
    ▼
pi-qqbot gateway                  ← 主动触发 agent turn
    → jira-fix skill / pr_lifecycle.py → Jira 评论；合入成功后清理 fix/<KEY> 分支与残留 worktree
    → QQ 回复
```

适配层只做验签和转发，不持有 Jira Token；Jira 评论由 Pi 执行的 `jira-fix` skill 完成。

## 启动

环境变量（可从 `~/.pi/jira-bot/.env` 自动加载）：

```bash
BITBUCKET_WEBHOOK_SECRET=...        # 必填
PI_QQBOT_PROACTIVE_DIR=~/.pi/qqbot/state/proactive  # 可选
PI_QQBOT_PEER=c2c:<openid>          # 可选，默认取 pi-qqbot allow[0]
ADAPTER_HOST=127.0.0.1
ADAPTER_PORT=8787
```

```bash
python webhook/bitbucket_adapter.py --host 127.0.0.1 --port 8787
# 或由 service/cloudflared-tunnel.py 在登录后自动拉起
```

## Cloudflare Tunnel

使用命名 Tunnel `hermes-jira`（保持现有配置兼容）或通过 `CLOUDFLARED_TUNNEL` 覆盖；入口指向 `http://127.0.0.1:8787`。

```bash
cloudflared tunnel run hermes-jira
```

## Bitbucket 仓库 Webhook

- URL：`https://<tunnel-host>/bitbucket`
- Triggers：Pull request merged + Pull request declined
- Secret：与 `BITBUCKET_WEBHOOK_SECRET` 一致

健康检查：`GET /health` 返回：

```json
{"ok": true, "service": "bitbucket-adapter", "handles": ["pullrequest:fulfilled", "pullrequest:rejected"], "jira_writer": "pi (not adapter)"}
```

幂等状态保存在 `~/.pi/jira-bot/jira-webhook-state/`，重试次数由 `ADAPTER_PI_RETRIES` 控制。
