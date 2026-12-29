---
name: jira-fix
description: "处理 /fix 与 Bitbucket PR 合入/拒绝反馈——编号修 Bug 建 PR；webhook 合入或 declined 时写 Jira 评论并回复 QQ。触发：/fix、纯编号、bitbucket_pr_fulfilled、bitbucket_pr_rejected"
triggers:
  - "/fix"
  - "jira-fix"
  - "修复bug"
  - "修 bug"
  - "bitbucket_pr_fulfilled"
  - "bitbucket_pr_rejected"
---

# Jira Bug 自动修复（编号 + 逐一执行）

当用户发送以下任一形式时执行本 skill：

- `/fix CG-xxx` / `/fix CG-a CG-b`
- `/fix 1` / `/fix 1 2` / `/fix 1,2`（依赖上一轮 `/jira-analyze` 的编号 session，TTL 30 分钟）
- 用户**只回复** `1` / `1,2` / `1 2`（无其它文字）→ 同等视为 `/fix` 编号
- 末尾可加产品线：`/fix CG-xxx overlay` 或 `/fix 1 overlay`
- **逐一执行，不要批量**：多 KEY 时**逐个**调用脚本（一次一个 KEY），不要一次传多个 KEY（见 Pitfalls #1）
- **指定 Fix Agent（单次，不改默认）**：自然语言或命令末尾带上即可  
  - 「修复 CG-xxx 使用 cursor」「/fix CG-xxx 用 cursor」「/fix 1 cursor」  
  - 「使用 claude」「用 copilot」同理  
  - 等价 CLI：`--agent cursor` / `--agent claude` / `--agent copilot`
- **指定 Model（有限别名）**：可与 agent 一起用  
  - Claude：`opus` / `sonnet` / `fable`（如「/fix CG-xxx opus」「使用 sonnet」）  
  - Cursor：`composer` / `grok`（如「/fix CG-xxx grok」；**cursor 默认 grok**）  
  - Copilot：`auto`（**copilot 默认 auto**），也可直接给 CLI 支持的完整模型 id  
  - 模型别名会推断 agent（`grok`→cursor，`opus`→claude，`auto`→copilot）；与显式 `--agent` 冲突则报错  
  - 等价 CLI：`--model opus|sonnet|fable|composer|grok|auto`  
  - 默认也可写在 `repos.json`：`"models": { "claude": "sonnet", "cursor": "grok", "copilot": "auto" }`  
  - 基建回退 claude→cursor 时：**忽略**本次 claude model，改用 `models.cursor`，未配置则 grok
- **Review Gate（可选）**：Fix 合规 + lint/test 后、push 前交叉审查  
  - `repos.json`：`"review": { "enabled": true, "agent": "claude", "model": "opus", "timeout_minutes": 20, "on_infra_fail": "reject" }`（本机可改用 cursor/grok 等）  
  - 未配置或 `enabled: false` → 关；override 可覆盖 project  
  - 单次覆盖：`--review` / `--no-review`，或 NL「需要审查」「跳过审查」  
  - Review 上下文：Summary + Description（截断同 Fix）+ **image 附件** + diff；只审不改  
  - 若 Review 输出是散文而非 JSON：在启发式判定出明确单向 PASS/FAIL 后再跑 **结构化抽取**（只读散文→JSON；不重审代码）；抽取结果不得翻转启发式 verdict；抽取失败则回退启发式短摘要 
  - PASS → push/PR；FAIL 或不通过的 infra（默认 reject）→ 不建 PR

**不要**把 Pi 分析出的根因/建议喂给 Fix Agent；脚本只读 Jira 原始字段。  
例外：
- 评论中有本 bot 写入的最新 **PR Declined** 记录 → 拒绝原因注入 Fix Agent prompt（指导重修）。
- 评论中有本 bot 写入的最新 **`[Hermes Review Fail]`** 块（Review Gate FAIL）→ summary/reasons/suggestions/risks 注入 Fix Agent prompt，作为下次修复的 reference。若其后已有成功修复 / PR 合入评论，则**不再注入**（视为已过期）。

## 前置条件

| 变量 | 说明 |
|------|------|
| `JIRA_USER_EMAIL` / `JIRA_API_TOKEN` / `JIRA_CLOUD_ID` | 读票 + 评论 |
| `BITBUCKET_USERNAME` / `BITBUCKET_APP_PASSWORD` | Bitbucket 建 PR |
| 本机仓库根目录 `config/repos.json` | 从 template 复制 |
| `config/repo-scope.json` | 仓库职责表，定位用。从 `repo-scope.template.json` 复制；维护见 `repo-scope` skill |
| `config/route-ledger.json` | 定位历史。首次由你创建（`{}` 即可），之后每次 `/fix` 追加 |
| `claude` CLI | 默认 Agent；基建失败回退 Cursor。编排层用 `--strict-mcp-config` + `--disallowedTools mcp__*` + `--append-system-prompt` **禁用 MCP**（含 Atlassian/Jira）。若模型仍无视 Summary 索要票详情：自动强化 prompt 重试一次，再失败则回退 Cursor |
| `repos.json` `monorepo_package` | 可选，相对 git 根的子包路径（如 `packages/overlay`）。命中后 Fix/Review prompt 聚焦该包；worktree/PR 仍在仓库根。缺省=整仓 |
| `agent` / Cursor Agent CLI | 用户指定 `cursor` 时需要 |
| `copilot` CLI（GitHub Copilot CLI） | 用户指定 `copilot` 时需要。编排层传 `--allow-all` + `--no-ask-user` + `--output-format text`，并按 `~/.copilot/mcp-config.json` 里的每个 server 逐个 `--deny-tool <server>` **禁用 MCP**（deny 优先于 allow）；**必须显式带 `--model`** ——账号默认模型可能不可用（`Model "X" is not available`），默认值 `auto` |

## 定位仓库（Locate — 必须先做，禁止跳过）

`/fix` 的仓库由**你**决定，脚本只负责执行。`jira_fix.py` 不传 `--repo` 时会用
`fixVersion` 兜底猜一个（输出里 `source=fallback`），**已经证明会猜错**
（CG-21351：猜 `cortex10-frontend`，实际在 `cortex-web`）。所以定位是硬步骤。

### 1. 读两份知识

| 文件 | 内容 |
|---|---|
| `config/repo-scope.json` | 仓库职责 + keywords（人工审过，6 条） |
| `config/route-ledger.json` | 同类 ticket 的历史落点（你写的，自己积累） |

用 `read_file` 读。文件不存在就跳过（路由仍可用，只是没有先验）。

### 2. 拿证据

```bash
python "{skillDir}/scripts/repos_resolve.py" <KEY> --candidates \
    --summary "<summary>" --description "<description>" \
    --component "<component>" --version "<fixVersion>"
```

返回 `[{repo, score, why, path, branch, branch_options[]}]`。

**看 `why`，不只看 `score`** ——「keyword: 邮件正文」比「version_lines (weak prior)」
可信得多；权重就是按这个偏置设计的（keyword +25、版本线只有 +10）。

### 3. 决策

| 情况 | 动作 |
|---|---|
| ledger 里有高度相似的 ticket | 直接用，不打扰用户 |
| 一个候选明显更强（按 why 判断） | 用，agent 会用 Step 0 验证 |
| 两个候选接近，或只有弱信号 | **问用户**（列候选 + why） |
| 无候选 | **问用户** |
| `branch_options[0].confidence == "low"` | 分支一并问用户 |

**拿不准就问，不要猜。** 一次问话的成本远低于一个错 PR。

### 4. 执行

```bash
python "{skillDir}/scripts/jira_fix.py" <KEY> --repo <repo> --branch <branch> [其他参数]
```

### 5. 回写 ledger

决策后（无论问没问过用户）往 `config/route-ledger.json` 追加：

```json
"CG-21351": {
  "chosen": "cortex-web",
  "candidates": [{"repo": "cortex-web", "score": 25, "why": ["keyword: 邮件正文"]}],
  "decided_by": "scope",
  "asked": false,
  "features": ["邮件", "mjml"],
  "outcome": "pending",
  "at": "2026-12-09T18:40:00+08:00"
}
```

`decided_by` 取 `ledger` / `scope` / `human`。拿到结果后把 `outcome` 更新成
`pr_created` / `merged` / `target_not_found` / `abandoned`。

**ledger 就是这里的「学习」**：写进去的条目下次同类 ticket 直接命中，不再问人。

### 6. `TARGET_NOT_FOUND` 不是失败，是「仓库猜错了」

agent 在 Step 0 找不到相关代码时会输出 `TARGET_NOT_FOUND: <搜过什么>`。
脚本返回：

```json
{"ok": false, "status": "target_not_found", "repo": "cortex-web", "searched": "..."}
```

**不要重跑、不要自动换仓库重试。** 拿着候选列表去问用户：

> `cortex-web` 里没找到这个 ticket 的代码（agent 搜了"邮件正文"）。
> 可能在：① xxx ② yyy —— 是哪个？

用户回答后用 `--repo` 重跑一次，ledger 里把 `decided_by` 记成 `human`。

### 无人在线（cron）

定位不确定时**不发 PR、不调 agent**：Jira 回帖列出候选 + `needs-human` 标记，
等用户下次指定。原则：**宁可不动手，也不要猜着改。**

## 交互（必须遵守）

若用户指定了 Agent / Model / Review 开关，**两步命令都必须带上**相同参数（或把 `cursor`/`claude`/`copilot`/`opus`/`grok`/`auto`/`需要审查`/`跳过审查` 等作为 targets token，脚本会识别）。

1. **先**用脚本解析目标（不跑修复），立刻回复用户「已开始」：

```
python "{skillDir}/scripts/jira_fix.py" <targets...> [--agent cursor|claude|copilot] [--model opus|sonnet|fable|composer|grok|auto] [--review|--no-review] --resolve-only
```

把 JSON 里的 `message_qq` 发给用户（例如 `🔧 已开始修复 CG-20926（agent=cursor）（model=grok）（review=on）…`）。

2. **再**跑全流程。**多 KEY 时必须逐一跑**（一次传一个 KEY），等上一个完成后再跑下一个。
   每票先按「定位仓库」章节确定 `--repo` / `--branch`，再执行：

```bash
# ① 定位（拿到候选，必要时问用户）—— 见上一章
python "{skillDir}/scripts/repos_resolve.py" CG-20926 --candidates --summary "..." --version "..."

# ② 执行（带 --repo / --branch）
python "{skillDir}/scripts/jira_fix.py" CG-20926 --repo cortex-web --branch qa
```

不要一次传多个 KEY（`jira_fix.py 1 2 3`）——脚本内串行在长时间运行中容易卡死（见 Pitfalls #1）。

示例：

```
python "{skillDir}/scripts/jira_fix.py" CG-20926
python "{skillDir}/scripts/jira_fix.py" CG-20926 --agent cursor
python "{skillDir}/scripts/jira_fix.py" CG-20926 --model grok
python "{skillDir}/scripts/jira_fix.py" CG-20926 --no-review
python "{skillDir}/scripts/jira_fix.py" CG-20926 需要审查
python "{skillDir}/scripts/jira_fix.py" CG-20926 使用cursor
python "{skillDir}/scripts/jira_fix.py" CG-20926 opus
python "{skillDir}/scripts/jira_fix.py" CG-20926 使用sonnet
python "{skillDir}/scripts/jira_fix.py" 1 2
python "{skillDir}/scripts/jira_fix.py" 1,2 overlay
python "{skillDir}/scripts/jira_fix.py" CG-20926 --dry-run
python "{skillDir}/scripts/repos_resolve.py" CG-20926 --candidates --summary "..."
python "{skillDir}/scripts/jira_fix.py" CG-20926 --repo cortex-web --branch qa
```

3. 结束后用最终 JSON 的 `message_qq` 回复用户。  
   - 单票：成功/失败一条  
   - 批量：含 `汇总: x/y 成功` 与每票结果  

4. 编号过期或不存在：把脚本 `error` / `message_qq` 原样告知，提示重新 `/jira-analyze` 或改用 KEY。不要自行猜编号。

## 会话文件

由 `jira-analyze` 自动写入 `$PI_JIRA_BOT_HOME/jira-fix-sessions/default.json`。  
调试：`python "{skillDir}/scripts/fix_session.py" show`

## 脚本职责（单票循环）

worktree `fix/<KEY>` → 下载 Jira 附件到 `.jira-fix-attachments/`（不入 commit）→ Fix agent → 校验 commit（无 commit 时编排层可兜底；有 commit 但 message 缺 KEY 时自动 amend tip）→ 可选 lint/test → **Review Gate**（若开启）→ PASS 后 push → PR → Jira 评论。  
失败时 JSON 含 `agent_log` / `review.review_log`（含完整 prompt）。Review FAIL 或 infra reject 时**不 push、不建 PR**；FAIL 时 Jira 评论含短摘要 + `[Hermes Review Fail]` 机器块，供下次 `/fix` 回灌。

**Bitbucket PR 韧性：** 建 PR 前先查是否已有 `OPEN` 同源分支 PR（幂等）；超时/断连/5xx 指数退避重试（默认 3 次）。若 **push 已成功** 但 PR 仍失败：`ok=false` + `partial=true` + `pushed=true`，Jira/QQ 发 ⚠️（含分支名与错误），**不要**当成整票修复失败而丢掉远端分支。

## 失败时

不要手动换 Agent 重试（脚本已处理基建回退）。直接转发 `message_qq`。  
若见「已 push，PR 失败」：告知用户分支已在远端，可手动建 PR 或稍后重跑 `/fix`（会复用已有 OPEN PR）。

## Pitfalls（2026-08 实战记录）

1. **批量跑会卡死**：一次传多个 KEY（如 `jira_fix.py 1 2 3 4`）在长时间串行中会卡住（python 进程无子进程、无网络活动、CPU 不动，但也不退出；Claude 已完成但 push/PR 阶段挂起）。**多票必须逐一跑**，每票完成后确认 ok 再跑下一票。
2. **worktree/分支残留冲突**：上一次失败（或中断）会留下 `fix/<KEY>` 分支和 worktree，重跑时报 `a branch named 'fix/<KEY>' already exists`。清理方法：
   ```bash
   cd <repo> && git worktree remove <wt路径> --force
   git branch -D fix/<KEY> && git worktree prune
   ```
   （worktree 在 `Temp/jira-fix-wt-*/` 下，用 `git worktree list` 找。）
3. **中断后丢失修复成果**：批量脚本被 kill 后，已完成的 worktree 会被清理、远端无分支，Claude 的 commit 丢失。若 agent 日志（`Temp/jira-fix-agent-logs/<KEY>-*.log`）显示 `subtype: success` 且 worktree 仍在 → 手动 `git push` + 建 PR + Jira 评论接管收尾。
4. **repos.json 双副本陷阱（本机 Windows 实测 2026-09）**：机器上存在两份 repos.json——仓库版 `C:\my-workspace\pi-jira-bot\config\repos.json`（gitignore，用户日常编辑）与运行时版 `%HERMES_HOME%\config\repos.json`。Hermes 执行 AppData skill 副本时 `find_repos_path()` 的 `parents[3]` = hermes 主目录 → **命中 HERMES_HOME\config\repos.json，不是仓库版**；只改仓库版不会生效（事故：旧快照 review=true 覆盖新配置，表现为 /fix 行为与 repos.json 不符）。**已用 hardlink 统一**（原生 symlink 需管理员/开发者模式，无权限回退 hardlink）：
   ```bash
   APP='%USERPROFILE%\.pi\jira-bot\config\repos.json'
   REPO='C:\my-workspace\hermes-jira-bot\config\repos.json'
   rm -f "$APP" && ln "$REPO" "$APP"   # 断链后重跑即可
   ```
   验证：`python -c "import os;print(os.path.samefile(r'C:\Users\chuancheng.hua\AppData\Local\hermes\config\repos.json', r'C:\my-workspace\hermes-jira-bot\config\repos.json'))"` → True。统一后 repos.json **无缓存、每次运行重新读盘** → 只编辑仓库版，下次 /fix 实时生效。⚠️ hardlink 在编辑器「temp+rename」保存或 git 整文件替换时静默断链，断后重跑 `ln`；想更稳可开 Windows 开发者模式换 symlink。
5. **`default.monorepo_package` 会继承污染 version_lines 票（2026-09 CG-21066 事故）**：repos_resolve 里 `base = _merge(project_defaults, default)`，无 override 票命中 `version_lines`（如 11.x → cortex10-frontend 传统仓库，无 packages/ 目录）后仍保留 base 的 `monorepo_package: packages/desktop` → 脚本建 worktree 后找不到该目录直接失败（agent 未启动、无 push）。**`monorepo_package` 只能放精确位置**：`versions."12.0"` 精确版本条目（12.x monorepo）或 product override（overlay 自带），**不要放 `CG.default`**。修复：从 default 移除该字段；version_lines 票恢复全仓修复。诊断方法：`python skills/jira-fix/scripts/repos_resolve.py CG --version "V11.12 Public Release"` 看 `monorepo_package` 是否应为 null。
6. **declined 中文反馈歧义 → 先人工确认方向，勿盲目重跑 agent（2026-09 CG-21066 实测）**：declined reason「不显示灰底是指`不要显示灰底`」是同义反复句式，sonnet 首次 + opus 注入 reason 重修**两次都跑反方向**（都理解成"补灰底"，实际 reviewer 要"移除/覆盖灰底"），opus 一次白烧 $3.65。**规则**：declined reason 语义含糊/同义反复时，先向用户给出 A/B 方向确认（如「加样式 vs 移除样式」），确认后再动手；CSS 类简单改动直接**手动精准修复**（读 SCSS 找 specificity 泄漏点，比 agent 便宜可靠），不必重跑 agent。**Bitbucket Cloud 无 reopen declined PR 端点**（`POST /pullrequests/{id}/reopen` → Resource not found）→ force push 同分支后需**新建 PR**（同源分支可重复建）。

7. **不传 `--repo` 会让脚本猜仓库，猜错时无声无息（2026-12 CG-21351 事故）**：脚本兜底走
   `fixVersion → version_lines`，把「邮件排版」的票指到了 `cortex10-frontend`，agent 在那个仓库
   里 0 命中却仍改了文件（改到另一个仓的编译产物），PR 白建。兜底输出一定带 `source=fallback`
   —— **看到 fallback 就等于「这个仓库不是我定的」**，先回「定位仓库」章节重新决策。
   同理，`--branch` 错了会安静地开一个 PR 到错的目标分支，比 repo 错更难发现。
8. **Fix Agent 越权去别的仓库修（2026-12 Anima 票事故）**：票被路由到 `cortex10-frontend`，但页面代码在 `cortex-web`。agent 没有回 `TARGET_NOT_FOUND`，而是自己在 `C:\workspace\cortex-web-cg<KEY>` 建 worktree、提交，脚本不知情也不清理，留下 8 个目录。现已在 Fix prompt 和 Claude system prompt 里要求 Step 0 找不到就回 `TARGET_NOT_FOUND`、禁止在本 worktree 之外建 worktree/分支/提交。若再发现 `C:\workspace` 下出现 `<repo>-cg*` 目录，按 `git worktree list` 核对后 `git worktree remove` 清理。

## Bitbucket PR 合入 / 拒绝（webhook → Pi QQ bot）

由薄适配层转发（**不是**适配层写 Jira）。按 `event_type` 执行：

### `bitbucket_pr_fulfilled`（合入）

```
python "{skillDir}/scripts/pr_lifecycle.py" fulfilled {key} --pr-url "{pr_url}" --pr-id "{pr_id}" --branch "{branch}" --base "{base}" --repo "{repository}" --actor "{merged_by}"
```

合入成功后脚本会删除该票的 `fix/<KEY>`：残留 worktree、本地分支、远端分支。只清分支名正好是 `fix/<KEY>` 的 PR。本地分支若有未包含在合入提交里的新提交，会保留并在结果里说明。拒绝的 PR 不清理。

用中文简短回复（可参考 `message_qq`，含清理结果）。不要再改代码、不要再开 PR。

### `bitbucket_pr_rejected`（Declined）

```
python "{skillDir}/scripts/pr_lifecycle.py" rejected {key} --pr-url "{pr_url}" --pr-id "{pr_id}" --branch "{branch}" --base "{base}" --repo "{repository}" --actor "{declined_by}" --reason "{reason}"
```

**必须**在 Jira 评论与 QQ 回复中带上 `reason`（若非空）。可参考 `message_qq`。不要自动重修，除非用户明确要求。
