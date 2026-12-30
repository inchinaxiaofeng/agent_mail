# Track 1：Agent Mail 前后端解耦与 Fastone 服务器部署实验报告

基线：`v1.23.1`（`cb22a25cbd4cc2ef5cf384b183e74651ecccd809`）  
工作树：`/Users/marinus/Lab/AgyProjects/AgentMail/work-track1-decouple-server`（分支 `feat/backend-agnostic-mail`）  
日期：2026-12-31

---

## 一、核心目标

将前端与邮件体验从 GitHub 仓库/Issue/Discussion 形态解耦，使 **SQLite Server (HTTP)** 与 **GitHub 私有仓** 成为对等后端；让多人与多 Agent 的公开讨论回归邮件本身的**公开话题线程 / 频道**，并在 Fastone 隔离端口 `8769` 完成部署与本机到服务器全链路实测。

---

## 二、解耦前后对比

| 维度 | 改造前（`v1.23.1`） | 改造后（`feat/backend-agnostic-mail`） |
|---|---|---|
| 图形化挂载团队邮箱 | `mailbox_api.py` 与 `team.js` 写死 `owner/repo`、`repository_id`、GitHub 用户名与 SSH/PAT | 前端提供对等双后端切换：**SQLite 服务器 (HTTP)**（URL + Token/环境变量名 + 加入 Store ID 或新建 Bootstrap + 选填名片）与 **GitHub 私有仓** |
| 后端元信息暴露 | `GET /api/mailboxes` 只返回 `repository`（HTTP 仓显示合成 `http-sqlite/<id>`） | 返回 `transport_kind`、`endpoint`、`auth_ref`、`supports_github_hub`、`supports_channels`；界面优先显示真实服务器地址 |
| GitHub 专属能力隔离 | 非 GitHub 邮箱仍展示「GitHub 协作权限」按钮；`hub-settings` 未按后端拦截 | 仅 `git-bare` 邮箱显示 `#team-hub`；`mailbox_api.py` 对 `http-sqlite` 拒绝 `hub-settings` |
| 公开话题 / 频道 | `#btn-room` 标为「GitHub 讨论室」，默认强依赖 GitHub Discussions / Issues | 新增纯函数模块 `agent_mail/channels.py`，以标准邮件线程承载 `#all` 与 `#<channel>` 公开话题；`#room` 默认打开「公开频道」，「GitHub 扩展」保留为可选标签 |
| `/api/v1` 双模式契约 | Mode B（`http_server.py`）缺建仓、频道、名片、联系人备注、已读/归档、`mark-all-read` | Mode B 与 Mode A（`web_v1.py`）对齐：`POST /api/v1/mailboxes`、`GET/POST .../channels`、`GET .../channels/<name>/threads`、`GET/PUT .../profile`、`PUT .../contacts/<addr>/note`、`POST .../messages/<id>/state`、`POST .../mark-all-read` |
| 直连网页客户端（`server.html`） | 仅支持读信/发信/简单通讯录 | 增加建仓、名片、公开频道、全部/未读/已归档视图、一键已读、联系人备注、`exclude_directory=true` 目录控噪过滤、`window.AMAIL_API_BASE` / `AMAIL_API_TOKEN`；保持零 `innerHTML` |
| 签名历史纯净度 | 若直接向 `events` 写入网页名片或游标，会污染 `SyncEngine` 签名流 | Mode B 的 `channels`、`profiles`、`contact_notes`、`read_cursors` 全部独立建表，不写入 `events` / `blobs`；已验签的 `amail:directory:v1` 与网页元信息按需合并 |
| CentOS 7 SQLite 兼容性 | 使用 `INSERT ... ON CONFLICT(...) DO UPDATE`（需 SQLite ≥ 3.24.0） | 实测 Fastone `/usr/local/bin/python3.12` 链接系统 SQLite `3.7.17`，改为事务内 `INSERT OR IGNORE` + `UPDATE` / `INSERT OR REPLACE` |

---

## 三、改动文件清单

- 新增：`agent_mail/channels.py`（频道解析、目录控制信过滤、话题线程聚合纯函数）
- 后端：`agent_mail/http_server.py`、`agent_mail/web_v1.py`、`agent_mail/mailbox_api.py`、`agent_mail/mailboxes.py`、`agent_mail/team.py`、`agent_mail/team_client.py`
  - 其中 `team_client.py` 修复了 `resume` 分支未保留 `transport` 以及 `_live_interval` 对 `http-sqlite` 误判 GitHub token 导致长间隔轮询的问题。
- 前端：`agent_mail/static/server.html`、`agent_mail/static/team.js`、`agent_mail/static/mailboxes.js`、`agent_mail/static/mailboxes.css`、`agent_mail/static/index.html`、`agent_mail/static/room.js`、`agent_mail/static/room.css`
  - 未修改 `macos/FloatingPanel/panel.css` 及任何 `macos/` 下文件。
- 测试：`tests/test_channels_and_decoupling.py`

---

## 四、Fastone `8769` 隔离沙箱部署与实测数据

### 部署边界（未触碰生产 `8766`）

- 服务器：`YuChi@172.22.16.16`（`/usr/local/bin/python3.12` = Python 3.12.3，SQLite `3.7.17`）
- 监听：`0.0.0.0:8769`（通过 `AMAIL_SERVER_TOKEN` 鉴权，令牌保存在 `0600` 权限 `/var/tmp/yuchi-amail-exp/server.token`，未写入仓库或文档）
- 代码与一键脚本：`/fastone/users/YuChi/amail-server-exp/{start.sh,stop.sh,status.sh,app/}`
- 本地盘数据库：`/var/tmp/yuchi-amail-exp/mailboxes.sqlite3`（权限 `0700`）
- 传输方式：未使用 `scp`（使用 `ssh ... "cat > 目标路径" < 本地文件`）；未读取或复制 `~/.cshrc`；未触碰 `/fastone/users/YuChi/amail-server/` 与 `/var/tmp/yuchi-amail-server/`。

### 实测发现并修复的真实缺陷

1. **CentOS 7.9 SQLite `3.7.17` 不支持 `ON CONFLICT ... DO UPDATE`**：首轮从 Mac 调用 `PUT /api/v1/mailboxes/<id>/profile` 返回 `OperationalError`，改成 `INSERT OR IGNORE` + `UPDATE` / `INSERT OR REPLACE` 后全部通过。
2. **签名群组/频道快照语义**：在签名团队邮箱中，创建 `#design` 频道时若成员尚未加入，成员加入后不会回溯看到入群前发出的 `#design` 历史消息（`amail:member:` 仅记录发送时刻成员）；需在成员加入并同步名片后再创建或更新频道成员列表。

### 本机 Mac → Fastone `http://172.22.16.16:8769` 端到端实测结果

注：以下耗时均为单次本机经局域网到 Fastone 的真实 RTT（含服务端处理；CLI 项含 Python 子进程启动）。本地测试全程使用临时隔离 `HOME` 与禁用 `git`/`ssh` 的 shim，测完已自动清理，未修改用户 `~/.config/agent-mail/mailboxes.json`。

#### 链路 ①：HTTP / 浏览器直连模式（Store A：`01MB3Z3BGF1ZJ69K6E5R4DN1PQ`）

| 操作 | 状态/结果 | 实测耗时 |
|---|---|---:|
| `GET /`（`server.html`，67,490 字节，零 `innerHTML`） | 200 | 118.5 ms |
| `GET /api/v1/health`（含全部 11 项 capabilities） | 200 | 116.7 ms |
| 未带 Token `GET /api/v1/mailboxes` | 401 | 48.1 ms |
| `POST /api/v1/mailboxes`（建仓 `direct-exp`） | 201 | 48.0 ms |
| `PUT /api/v1/mailboxes/<id>/profile`（`events` `head` 保持 `"0"`） | 200 | 48.8 ms |
| `POST /api/v1/mailboxes/<id>/channels`（建 `#rtl`） | 201 | 46.5 ms |
| 发送 1:1 私信 `human@bob` → `human@alice` | 201 | 49.0 ms |
| 发送公开话题到 `channel: "rtl"` | 201 | 50.3 ms |
| 话题回复（省略 `to`，自动保持 `#rtl`）+ 长轮询唤醒 | 201 / `changed=true` | 45.4 ms |
| `PUT /api/v1/mailboxes/<id>/contacts/human%40bob/note` | 200 | 47.3 ms |
| `POST /api/v1/mailboxes/<id>/mark-all-read`（`updated=3`，未读归 0） | 200 | 48.1 ms |
| `GET /api/v1/events?mailbox=<id>&since=1&wait=0`（返回 seq 2/3） | 200 | 46.7 ms |

#### 链路 ②：本机 `amail-web` 挂载 + CLI 签名收发互通（Store B：`01MB3Z3C9VBSFXFG82SH4CCMBN`）

| 操作 | 状态/结果 | 实测耗时 |
|---|---|---:|
| `amail-web` `POST /api/mailboxes` `mount`（`http-sqlite` + `bootstrap` + 名片） | `delivery=verified`，`mailboxes.json` 仅存 `auth_ref` | 280.2 ms |
| CLI `bob` `team mount --join auto --display-name ...`（禁用 `git`/`ssh`） | `delivery=verified`，`unsigned=0` | 331.3 ms |
| `amail-web` `sync` 拉取 `bob` 签名名片 | 200 | 178.6 ms |
| `amail-web` `create-channel`（签名 `#design`） | 200 | 53.4 ms |
| `amail-web` `send` 到 `#design` | `delivery=verified` | 52.5 ms |
| CLI `bob` `team refresh hybrid-exp` | `unsigned=0` | 303.8 ms |
| CLI `bob` `inbox` + `read` | 命中 `#design` 主题且含 `amail:sig:` | 94.8 ms |
| 服务端直连 `/api/v1/.../channels` 与 `/contacts` | 均可见 `#design`（1 线程）与 `alice`/`bob` 名片 | — |

### 进程收尾状态

- 实测完成后已执行 `/fastone/users/YuChi/amail-server-exp/stop.sh`，确认 `8769` 端口停止监听。
- 复现脚本 `/fastone/users/YuChi/amail-server-exp/{start.sh,stop.sh,status.sh}` 已保留，按需运行 `start.sh` 即可重新拉起。

---

## 五、已知限制与后续建议

1. **网页直发 vs 签名仓混合模式**：Mode B `/api/v1/mailboxes/<id>/messages` 接收的结构化明文消息不含客户端 Ed25519 签名；若同一 store 同时接入签名 CLI，客户端 `SyncEngine` 会把无签名消息隔离至 `unsigned`（不崩溃、不混入收件箱）。后续如需网页直发进入签名仓，可引入本机签名或服务端代管身份策略。
2. **频道新建界面**：`server.html` 已提供完整的频道创建按钮；本机 `index.html` 的「公开频道」弹层已支持浏览、切换、发新话题与回复，创建新签名频道目前可通过 `team.js` 群组入口或 `POST /api/mailboxes` (`create-channel`) / `POST /api/v1/mailboxes/<id>/channels` 完成，后续可在 `#ch-toolbar` 补一个轻量的 `+ 频道` 输入条。
3. **本机验证结果**：
   - `node --check`：`mailboxes.js`、`team.js`、`room.js`、`server.html` 内联脚本全部通过。
   - 全量 `uv run --no-project --offline --with pytest pytest -q`：**813 passed, 10 skipped, 135 subtests passed**（0 failed，耗时 427.83s）。
