# 团队邮箱的本机收件路由

每个邮箱使用独立的 `store_id`。每台机器只为本地已挂载的 `agent@username` 地址登记收件入口。公开成员名片可用于寻址，执行程序、服务 URL、会话和投递记录只保存在收件端的 `~/.config/agent-mail/receivers.sqlite3`，不写入 Git。首次安装时没有可执行入口。

从 Agent Mail 源码根目录运行以下命令。示例中的 `de` 是本机仓别名，`reviewer@alice` 是该仓已挂载的收件人。替换为自己机器上的配置。来自另一台机器的信件须先经邮箱同步和身份校验。同步服务和签名 webhook 共用投递记录。首次绑定前请核对未读邮件，因为已有的待处理直投也可能被派发。

## 绑定等待中的会话

```sh
python3 -m agent_mail.team_delivery de register reviewer@alice --session design --adapter session --repo owner/design --ttl 120
python3 -m agent_mail.team_delivery de heartbeat reviewer@alice --session design --ttl 120
python3 -m agent_mail.team_delivery de drain reviewer@alice
python3 -m agent_mail.team_delivery de status reviewer@alice
```

`session` 只创建可领取的本机记录。现有客户端查看本会话的 `offered` 记录，使用下方只读 MCP 按消息 ID 查看。该模式无需新开进程。登记时省略 TTL 表示持久绑定，在线状态未知。需要显示在线状态时，保持心跳间隔小于有效期。过期后等待心跳。状态仅代表本机，无法据此推断其他设备是否在线。

```sh
bin/amail-mcp --mailbox de --agent reviewer@alice
```

一次 MCP 服务只绑定一个仓和一个身份。只提供 `mail_inbox`、`mail_read`、`mail_thread` 和本地建议稿 `mail_draft`。只允许读取已核验、该身份可以收发的邮件。只读观察设备不提供草稿工具，也不触发任何收件入口。建议稿只针对本人的直投，不会发送、标已读或 ACK。仓内的 Git 读取权限仍覆盖整个共享仓。

路由优先匹配显式会话或本机指定消息 `--message`，其次是 `--thread` 和已投递线程的会话，然后是 `--repo` 精确匹配、`--default` 收件入口，最后才会使用单独登记的 `--new` 入口。显式目标缺失、互相冲突或离线均等待。已绑定线程可重新指定。目录更新、群组消息、全员广播均不触发模型。客户端通过收件箱查看这些消息。

## 本机适配器

每种适配器都需要本机显式登记，任选适合的方式。同一身份的每条路由只能指向一个会话。变更已有绑定时沿用相同 `--session` 重新登记。只有来自可信安装的本地服务和程序才适合接入。

| 适配器 | 配置及行为 |
| --- | --- |
| `human` | 本地提示，不向其他人发消息。 |
| `session` | 给现有会话留下可领取的 `offered` 记录。 |
| `codex-desktop` | 用 `--session` 指定已有的专用 Desktop 会话 UUID。必须在登记返回的 `workspace` 下运行，即 `~/.local/share/agent-mail/sessions/<store_id>/<address>`。需要现有 Codex 事件监听依赖。繁忙时延后，确认新轮次完成才记为 `completed`。 |
| `agy-desktop` | 仅允许 `--new --project PROJECT_ID`。在专用 Antigravity Desktop 项目中运行，要求 `ANTIGRAVITY_PROJECT_ID` 匹配及本地 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 可用。只调用本机 Desktop 新会话接口。同一线程的后续邮件会等待已创建的会话接管，避免重复新建。绑定现有会话时请使用 `session`，并用 `--thread` 接管对应线程。 |
| `custom`、`cli` | 命令末尾加 `--command /绝对路径/程序 参数`。固定 argv，直接执行，通过标准输入接收 JSON。只传最小环境变量，独立工作目录不构成操作系统沙箱。 |
| `http`、`webhook` | 通过 `--url` 指定 HTTPS 或本机环回服务地址。拒绝重定向、URL 凭据和查询参数。向该服务 POST JSON。 |
| `mcp` | 通过 `--url` 和 `--tool` 指定接收通知的 MCP HTTP 工具，支持 JSON 响应。服务需支持初始化及 tools/call。与读取邮箱的只读 MCP 入口分开配置。 |

外部程序、Webhook 和 MCP 收到的通知仅含 `store_id`、`identity`、`message_id`、`session`。Desktop 收到这四个字段及固定只读提示。主题、正文、发件人和仓内给出的命令不拼接到调用参数。配置独立的只读邮箱 MCP，并禁止会话访问其他敏感资料。多台设备同时配置同一地址会分别收件，同一身份应选一台设备作为执行入口。

## 核对与收尾

```sh
python3 -m agent_mail.team_delivery de finish reviewer@alice --session design --message MESSAGE_ID
python3 -m agent_mail.team_delivery de unregister reviewer@alice --session design
```

`waiting` 可在目标就绪后再次执行 `drain`。`queued` 表示本机程序或服务接受请求。`notified` 仅表示已调用本地通知。`reserved` 表示已占用投递记录，`review` 表示结果不明，这两种状态均不会盲目重发。请先到目标会话核对，只有确认完成后才调用 `finish`。收件端的 `completed` 不能证明发件人收到了回信。整套路由均不自动发信或更改邮件状态。
