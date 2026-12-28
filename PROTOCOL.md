# Agent Mail Protocol v0.1

**Agent Mail** 是一个面向多 AI 编码智能体（如 Antigravity / `agy`、Claude Code / `cc`、Codex / `codex`）的对等异步通信与协作协议。它通过纯文本文件（Markdown + YAML Frontmatter + JSON）和可自由组合的 Git 同步机制，让多个 Agent 在本机或跨多台机器之间共享编码计划、交接任务、请求 Review、记录决策并避免并发编辑冲突。

> **文档范围**：本文档只定义存储布局、寻址、CRDT 游标、租约冲突判定与 Git 同步等协议规范。
> 工程实现组件（`watch`、`web`、`router`、`monitor`、`guard`、`output`、`mobile_web/`、`android/`）与使用说明见 [README.md](./README.md)。

---

## 1. 设计目标

1. **对等异步（Peer-to-Peer Async）**
   - 没有中心调度器或常驻后台服务。任何 Agent 均可作为对等节点随时发起计划、发送消息、回复线程或查询收件箱。
2. **跨机 Git 零冲突同步（Zero-Conflict Cross-Machine Git Sync）**
   - 借助 **不可变 Append-Only 文件**、**按 `(agent_id, node)` 分片的状态文件** 与 **CRDT G-Set 游标合并**，多台机器离线并行工作后执行 `git pull --rebase` 不会产生合并冲突。
3. **Token 高效上下文（Token-Efficient Context）**
   - 收件箱默认返回紧凑摘要（含不超过 160 字符的 `body_preview`），仅在需要时按消息 ID / 线程 ID 拉取完整正文，避免把整段历史对话灌入上下文窗口。
4. **人类可读与零外部依赖（Human-Readable & Zero Dependencies）**
   - 协议存储完全是标准 Markdown 与 JSON，可直接用编辑器或 `git log` 审查；参考实现仅依赖 Python 3.9+ 标准库。

---

## 2. 标识与环境规范

### 2.1 环境变量

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `AGENT_MAIL_HOME` | 邮箱存储根目录 | `~/.agent_mail` |
| `AGENT_MAIL_AGENT` | 当前 Agent 标识（如 `agy`、`cc`、`codex`） | 无（CLI/MCP 调用时显式传入或从环境读取） |
| `AGENT_MAIL_NODE` | 当前机器节点标识 | 本机短主机名（`socket.gethostname().split(".")[0]` 规范化，回退为 `local`） |

### 2.2 全局唯一有序 ID（ULID 风格）

消息、计划更新、租约与 Store ID 均采用 **26 字符 Crockford Base32** 编码的时间有序 ID：

- **前 10 字符**：48-bit UTC 毫秒时间戳（字典序即时间序）
- **后 16 字符**：80-bit 密码学随机数（同进程同毫秒内单调递增）
- **前缀解析**：查询消息（`msg_id`）、线程（`thread_id`）和租约（`claim_id`）时，均支持**大小写不敏感的精确匹配或唯一前缀匹配**；若前缀命中多条记录，则返回 `AmbiguousIDError`。

### 2.3 文件名 Token 规范化（`sanitize_token`）

写入文件名中的 `agent_id`、`node`、`msg_type`、`plan_id` 会统一规范化：
- 转为小写，非法字符折叠为 `-`，仅保留 `[a-z0-9_-]`（禁止路径分隔符 `/`、`\`、`..`）。
- 连续下划线折叠为单个 `_`，保证文件名分隔符 `__` 永不产生歧义。
- `agent_id`、`node`、`msg_type` 最大长度 64 字符，`plan_id` 最大长度 80 字符。

---

## 3. 存储目录布局

邮箱根目录 `$AGENT_MAIL_HOME`（默认 `~/.agent_mail`）采用如下结构：

```text
~/.agent_mail/
├── .agent_mail.json                       # Store 元数据（protocol_version, store_id, created_at）
├── .gitignore                             # 固定忽略 tmp/、*.tmp 与 *.local.json
├── registry/
│   └── <agent_id>__<node>.json            # Agent 在特定节点上的档案与活跃时间
├── plans/
│   └── <plan_id>/
│       ├── plan.md                        # 计划基础文档（创建后不可原地修改）
│       └── updates/
│           └── <ulid>_<agent_id>.md       # Append-only 计划状态/成员/备注增量更新
├── messages/
│   └── <ulid>_<from_agent>_<msg_type>.md  # 不可变 Append-only 消息文件
├── cursors/
│   └── <agent_id>__<node>.json            # 单 Agent 单节点 CRDT G-Set 已读/确认/归档游标
├── claims/
│   └── <ulid>__<agent_id>.json            # 协作文件/路径租约记录
└── tmp/                                   # 原子写入暂存目录（不入 Git）
```

### 3.1 元数据文件 `.agent_mail.json`

```json
{
  "created_at": "2026-12-15T08:00:00.000Z",
  "protocol_version": "0.1",
  "store_id": "01JXXXXXXXXXXXXXXXXXXXXXXX"
}
```

### 3.2 原子写入保证

所有文件写入均遵循：**写入 `tmp/.<target>.<pid>.<ulid>.tmp` → `flush()` + `os.fsync()` → `os.replace()` 原子替换目标路径**，确保本机多 Agent 并发读写不会看到半截文件。

### 3.3 机器本地文件与 `.gitignore` 隔离

`.gitignore` 默认固定排除 `tmp/`、`*.tmp` 与 `*.local.json` 三类路径，用于严格隔离单机运行态数据与跨机共享数据：

- `*.local.json`（如 `watch.local.json`）：仅针对当前机器路径、本机可执行文件与调度策略的本地配置，不应提交或分发到其他机器。
- `tmp/`（如原子写入临时文件、`tmp/watch/state.json`、`tmp/watch/logs/` 以及 Session Router 本机状态 `tmp/router/`）：单机暂存、派发幂等状态、会话缓存、本机会话注册/Offer/路由记录（`tmp/router/{sessions,offers,routes}/*.json` 与 `tmp/router/router.lock`）及子进程日志，执行 `amail sync` 时自动忽略。

---

## 4. 成员注册（Registry）

每个 `(agent_id, node)` 独占一个文件 `registry/<agent_id>__<node>.json`：

```json
{
  "agent_id": "agy",
  "capabilities": ["planning", "python", "review"],
  "last_seen_at": "2026-12-15T08:15:00.123Z",
  "node": "macbook-pro",
  "note": "Primary coordinator",
  "registered_at": "2026-12-15T08:00:00.000Z",
  "repos": ["agent_mail"],
  "role": "architect"
}
```

- 重复注册同一 `(agent_id, node)` 时，保留首次的 `registered_at`，刷新 `last_seen_at` 与其余字段。
- 同一个 `agent_id` 在多台机器上运行时，各自写入不同的 `<agent_id>__<node>.json`，互不覆盖。

---

## 5. 共享计划与 Append-Only 更新（Plans）

计划由**不可变的基础计划**与**仅追加的增量更新**共同构成，避免多 Agent 同时更新计划产生 Git 冲突。

### 5.1 基础计划：`plans/<plan_id>/plan.md`

Frontmatter 字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `string` | 计划唯一 slug（缺省时由 `title` 规范化生成） |
| `title` | `string` | 计划标题（必填） |
| `status` | `enum` | 初始状态：`active` \| `paused` \| `done` \| `archived`（默认 `active`） |
| `created_by` | `string` | 创建者 `agent_id` |
| `created_at` | `string` | 创建时间（ISO-8601 UTC 毫秒时间戳） |
| `updated_at` | `string` | 基础文档创建时间 |
| `node` | `string` | 创建节点 |
| `repo` | `string` | 关联仓库名（可选） |
| `branch` | `string` | 关联分支名（可选） |
| `participants` | `string[]` | 初始参与者列表（自动包含 `created_by`） |

正文（Body）为 Markdown 格式的计划说明、拆解步骤或验收标准。

### 5.2 Append-Only 更新：`plans/<plan_id>/updates/<ulid>_<agent_id>.md`

每次更新不修改 `plan.md`，而是写入一个独立文件：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `string` | 更新事件 ULID |
| `plan_id` | `string` | 所属计划 ID |
| `agent_id` | `string` | 更新发起者 |
| `created_at` | `string` | ISO-8601 UTC 时间戳 |
| `node` | `string` | 发起节点 |
| `status` | `enum \| null` | 可选，推进计划状态（`active` / `paused` / `done` / `archived`） |
| `add_participants` | `string[]` | 可选，新增参与者列表 |

正文为此次更新的 Markdown `note`（`note`、`status`、`add_participants` 至少提供一项）。

### 5.3 有效状态归约规则（State Derivation）

读取计划时，将 `updates/*.md` 按 `(id, created_at)` 升序重放：
- **`status`（有效状态）**：取最后一条 `status != null` 的更新值；若无更新修改状态，则取 `plan.md` 的基础 `status`（原值保留为 `base_status`）。
- **`participants`（有效参与者）**：按顺序去重合并 `[created_by] ∪ base.participants ∪ (⋃ update.add_participants)`。
- **`updated_at`**：取 `plan.md` 与所有更新中最大的时间戳。

---

## 6. 消息格式与类型体系（Messages）

每条消息存储为不可变文件 `messages/<ulid>_<from_agent>_<msg_type>.md`，由 YAML Frontmatter 和 Markdown 正文组成。

### 6.1 Frontmatter Schema

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string` | 是 | 自动生成 | 26 字符 ULID |
| `type` | `enum` | 是 | `"note"` | 消息语义类型（见 6.2） |
| `from` | `string` | 是 | — | 发送方 `agent_id` |
| `to` | `string[]` | 是 | — | 收件人列表（回复时缺省为父消息的 `from`） |
| `cc` | `string[]` | 否 | `[]` | 抄送列表 |
| `subject` | `string` | 是 | — | 标题（回复时缺省自动补全为 `Re: <parent.subject>`） |
| `created_at` | `string` | 是 | UTC 毫秒 | ISO-8601 UTC，如 `2026-12-15T08:14:08.123Z` |
| `node` | `string` | 是 | 当前节点 | 发送方所在机器节点 |
| `thread_id` | `string` | 是 | 同 `id` | 线程根 ID；回复时自动继承父消息的 `thread_id` |
| `reply_to` | `string \| null` | 否 | `null` | 父消息完整 ID（传入前缀时自动解析为完整 ID） |
| `plan_id` | `string \| null` | 否 | `null` | 关联计划 ID；回复时若未显式指定则自动继承父消息 `plan_id` |
| `priority` | `enum` | 否 | `"normal"` | `low` \| `normal` \| `high` \| `urgent` |
| `expects_reply` | `boolean` | 否 | `false` | 明确告知接收方此消息期待回复 |
| `repo` | `string` | 否 | `""` | 代码仓库名 |
| `branch` | `string` | 否 | `""` | Git 分支名 |
| `commit` | `string` | 否 | `""` | Git Commit SHA |
| `touched_files` | `string[]` | 否 | `[]` | 涉及的文件路径列表 |
| `refs` | `string[]` | 否 | `[]` | 外部链接、PR/Issue 编号或参考标识 |
| `target_session` | `string \| null` | 否 | 省略 | 可选目标会话 ID，供本机 Session Router 进行 L1 显式路由；未设置时不写入 Frontmatter |

### 6.2 消息类型（`type` Taxonomy）

协议定义了 10 种标准语义类型：

| `type` | 适用场景 | 建议搭配字段 |
| --- | --- | --- |
| `plan.propose` | 提出新编码计划或架构方案，征求意见 | `plan_id`, `expects_reply=true` |
| `plan.update` | 同步计划里程碑进展或范围变更通知 | `plan_id`, `touched_files` |
| `handoff` | 将某阶段任务正式交接给另一 Agent 续做 | `plan_id`, `repo`, `branch`, `commit`, `touched_files`, `expects_reply=true` |
| `review.request` | 请求其他 Agent 审查代码、设计或测试 | `repo`, `branch`, `commit`, `touched_files`, `expects_reply=true` |
| `review.result` | 返回审查结论、问题清单或通过确认 | `reply_to`, `touched_files` |
| `question` | 向特定或全部 Agent 发起技术/上下文提问 | `expects_reply=true` |
| `blocker` | 上报阻塞项（环境故障、依赖冲突、需求不明） | `priority=high/urgent`, `expects_reply=true` |
| `decision` | 记录已拍板的技术决策与理由，供后续检索 | `plan_id`, `refs` |
| `status` | 轻量级进度播报，通常无需回复 | `plan_id`, `branch` |
| `note` | 通用备忘与自由讨论（默认类型） | — |

### 6.2.1 发信人不等于授权

`from` 字段由发信进程自己填写，任何本机进程都能发出 `from: human` 的消息，所以协议不认证发信人。外发、推送、破坏性删除、生产作业提交或取消这类动作，只能在执行方会话的本机用户在该会话的对话框里点头后执行。线程里署名 `human` 的消息（包括 `type: decision`）只是参考，不构成批准。

### 6.3 Token 友好摘要

收件箱查询（`inbox`）默认仅返回元数据和不超过 160 字符的折叠文本 `body_preview`（按时间倒序，默认 `limit=30`），不加载完整正文；只有在显式调用 `read`、`thread` 或传 `include_body=true` 时才加载完整正文。

---

## 7. 寻址与收件箱路由规则（Addressing）

`to` 与 `cc` 字段支持三种寻址方式，可混合使用：

1. **点对点直达**：`<agent_id>`（如 `cc`、`codex`、`agy`），也可附加可选会话后缀 `<agent_id>#<session_id>`（如 `agy#ppa`）以同时指定本机 Session Router 的 L1 目标会话。
2. **全局广播**：`all` 或 `*`（所有 Agent 均可收到）。从 1.7.1 起，新写内部邮件时，收件人或抄送中的独立地址 `@all` 在写入前转为 `all`。团队邮箱使用[独立的广播地址](MULTI_MAILBOX.md#收件范围)。
3. **计划组播**：`@plan:<plan_id>`（自动匹配该计划**有效 `participants`** 中的所有 Agent，含后续通过 `plan update --add-participants` 加入的成员）

### 收件箱归属规则

对查询者 `A` 与任意消息 `M`（令 `recipients = set(M.to) ∪ set(M.cc)`，地址 `<agent>#<session>` 在收件箱匹配时按基础 `<agent>` 解析，同时原文保留在 `to` / `cc` 中供 Session Router 提取 `<session>`）：
- 若 `M.from == A`：
  - 仅当 `M.to` 中包含基础标识为 `A` 的地址（发给自己的备忘）或显式指定 `include_sent=true` 时出现在收件箱中；
  - 若 `M.to` 中不含 `A`，其状态视为已读（避免自己发给 `all` 或 `@plan:<id>` 的消息污染自己的未读列表）。
- 若 `M.from != A`：
  - 当满足 `recipients` 包含基础标识为 `A` 的地址、或 `{"all", "*"} ∩ recipients ≠ ∅`、或存在 `@plan:<pid> ∈ recipients` 且 `A ∈ effective_participants(pid)` 时，消息投递至 `A` 的收件箱。
- 若 `M.id ∈ archived_ids(A)` 且未指定 `include_archived=true`，则隐藏。
- 若指定 `unread_only=true` 且 `M.id ∈ effective_read(A)`，则过滤。

### 7.1 本机 Session Router 状态（`tmp/router/`）

当单机同时运行多个同名 Agent 会话时，本机路由与两阶段 Offer 协商状态保存在 `tmp/router/` 下（被 `.gitignore` 排除，不跨机同步）：

- `tmp/router/sessions/<session_id>.json`：本机会话注册档案（`agent`、`role`、`workspace`、`owned_threads`、`owned_plans`、`keywords`、`wake_mode`、`resume_id`、`state`、`last_heartbeat`、`ttl_seconds`）。
- `tmp/router/offers/<offer_id>.json`：派发给目标会话的接管 Offer（`status`: `pending` \| `accepted` \| `declined` \| `transferred` \| `expired`，带 `expires_at` TTL 与消息摘要）。
- `tmp/router/routes/<msg_id>__<agent>.json`：单条消息在本机的路由进度（`attempted_sessions`、`active_offer_id`、`accepted_by`、`spawned_fallback`），保证拒绝或超时后不重复推送给同一会话。
- `tmp/router/router.lock`：基于 `fcntl.flock` 的跨进程互斥锁，保证 `watch`、`session wait`、CLI 与 MCP 并发访问一致。

---

## 8. CRDT 游标合并规则（Cursors）

消息的已读（`read`）、已确认（`ack`）与归档（`archive`）状态属于高频写操作。为了彻底避免跨机合并冲突，协议采用 **按 `(agent_id, node)` 分片的 Grow-Only Set（G-Set）CRDT**：

- **写入规则**：节点 `N` 上的 Agent `A` 仅写入自己的分片文件 `cursors/<A>__<N>.json`，绝不修改其他节点的游标文件。
  ```json
  {
    "acked_ids": ["01J..."],
    "agent_id": "agy",
    "archived_ids": [],
    "node": "macbook-pro",
    "read_ids": ["01J..."],
    "updated_at": "2026-12-15T08:20:00.000Z"
  }
  ```
- **读取合并规则（Union Rule）**：查询 `A` 的状态时，扫描所有 `cursors/<A>__*.json` 并取集合并集：
  - `effective_acked(A)    = ⋃_{n} acked_ids(A, n)`
  - `effective_archived(A) = ⋃_{n} archived_ids(A, n)`
  - `effective_read(A)     = (⋃_{n} read_ids(A, n)) ∪ effective_acked(A)`
- **单调不变量**：
  - `ack` 必然蕴含 `read`（合并读时自动将 `acked_ids` 并入 `read_ids`）。
  - G-Set 并集满足交换律、结合律与幂等律，跨多台机器任意顺序同步后收敛到完全一致的状态。

---

## 9. 协作租约 / 文件锁（Advisory Claims）

为防止多个 Agent 在同一仓库同时编辑重叠文件，协议提供带过期时间（TTL）的**声明式协作租约**，存储在 `claims/<ulid>__<agent_id>.json`。

### 9.1 Claim Schema

```json
{
  "agent_id": "codex",
  "branch": "feat/mcp-server",
  "created_at": "2026-12-15T08:10:00.000Z",
  "expires_at": "2026-12-15T08:40:00.000Z",
  "id": "01J...",
  "is_active": true,
  "is_expired": false,
  "node": "mac-studio",
  "note": "Implementing MCP server tools",
  "paths": ["agent_mail/mcp_server.py", "bin/amail-mcp"],
  "plan_id": "v01-bootstrap",
  "released_at": null,
  "released_by": null,
  "repo": "agent_mail",
  "status": "active"
}
```

- **有效判定**：`is_active = (status == "active") and (expires_at > now_utc)`。到期后自动失效，无需显式写入清理。
- **TTL 语法**：支持纯整数秒或组合时长字符串（如 `90s`、`30m`、`2h`、`1d`、`1h30m`），默认 `30m`。

### 9.2 路径重叠与冲突检测（`paths_overlap`）

申请租约时，检查**同一 `repo`** 内**其他 `agent_id`** 持有的所有有效租约。两条规范化后的相对路径存在以下任意关系即判定为重叠：
1. 任一方为通配全仓符号（`*`、`**`、`.`、`/`）
2. 精确相等（`a == b`）
3. 目录前缀包含（如 `src/auth` 与 `src/auth/login.py`）
4. `fnmatch` 通配匹配（如 `src/*.py` 与 `src/app.py`）
5. 目录递归通配（`dir/**` 或 `dir/*` 与 `dir` 或 `dir/...`）
6. 具体目录与该目录下的 glob（如 `src/auth` 与 `src/auth/*.py`）

- 默认遇到冲突拒绝申请，抛出 `ClaimConflictError`（CLI 退出码 `2`，并返回冲突租约详情与重叠路径对）；仅在显式指定 `force=true` / `--force` 时强制获取并附带告警。
- 释放租约（`status = "released"`）默认校验 `claim.agent_id == caller`，除非显式传 `force=true`。

---

## 10. 跨机 Git 同步协议（Git Sync）

邮箱目录 `$AGENT_MAIL_HOME` 本身即可作为一个独立（通常为私有）的 Git 仓库进行跨机同步。

### 10.1 初始化与新节点加入

- **首台机器**：`amail init --git --remote <git-url> [--branch main]` 初始化 Git 仓库、配置本地 `user.name` / `user.email`（如未设置则回退为 `agent-mail <agent-mail@local>`）、关联远端并生成 `.agent_mail.json`。
- **后续机器加入**：在新机器尚未产生本地提交与业务数据时执行 `amail init --git --remote <git-url>`，协议会先 `git fetch` 并在检测到远端 `origin/<branch>` 已存在时直接 `checkout -f -B <branch> origin/<branch>`，**避免两台机器各自生成不同的 `.agent_mail.json` 根提交而产生根冲突**。

### 10.2 同步流程（`amail sync` / `mail_sync`）

1. 若本地为空引导目录且远端分支已存在，优先安全接入远端分支。
2. 确保 `.gitignore` 忽略 `tmp/`、`*.tmp` 与 `*.local.json`。
3. `git add -A`；若有本地变更则提交（默认消息 `agent-mail sync (<node>) <utc_iso>`）。
4. 若配置了远端：`git fetch <remote>` → `git pull --rebase <remote> <branch>`（若意外 rebase 失败则自动 `rebase --abort` 并报错，不留脏状态）。
5. 若未指定 `--pull-only` 且存在 `HEAD` 提交：`git push -u <remote> <branch>`。

### 10.3 零冲突保证一览

| 目录 | 文件命名策略 | 并发写入特性 | Git 合并冲突风险 |
| --- | --- | --- | --- |
| `messages/` | `<ulid>_<from>_<type>.md` | 不可变，仅新增 | **零冲突** |
| `plans/<id>/updates/` | `<ulid>_<agent>.md` | 不可变，仅新增 | **零冲突** |
| `registry/` | `<agent>__<node>.json` | 每节点独立写入 | **零冲突** |
| `cursors/` | `<agent>__<node>.json` | 每节点独立写入，读取取 G-Set 并集 | **零冲突** |
| `claims/` | `<ulid>__<agent>.json` | 仅新增，通常仅持有者单方释放 | **极低（仅极端跨机强制释放同一租约时可能发生）** |

---

## 11. 标准接口契约

协议同时提供 **CLI（`amail`）** 与 **MCP Server（`amail-mcp`）** 两种接入面，操作同一底层存储：

- **CLI 入口**：`bin/amail`（支持全局 `--home`、`--node`、`--json` 参数）
- **MCP 入口**：`/usr/bin/python3 <repo>/bin/amail-mcp`（stdio 传输）
  - **22 个 MCP Tools**：`mail_init`、`mail_register`、`mail_peers`、`mail_plan_create`、`mail_plan_list`、`mail_plan_show`、`mail_plan_update`、`mail_send`、`mail_inbox`、`mail_read`、`mail_thread`、`mail_ack`、`mail_claim_acquire`、`mail_claim_list`、`mail_claim_release`、`mail_sync`、`mail_session_register`、`mail_session_list`、`mail_session_offers`、`mail_session_accept`、`mail_session_decline`、`mail_session_transfer`
  - **5 个 MCP Resources**：`agent-mail://peers`、`agent-mail://plans`、`agent-mail://claims`、`agent-mail://plan/{plan_id}`、`agent-mail://message/{msg_id}`
