# 团队邮箱的本机收件路由

每个邮箱使用独立的 `store_id`。每台机器只为本地已挂载的 `agent@username` 地址登记收件入口。公开成员名片可用于寻址，执行程序、服务 URL、会话和投递记录只保存在收件端的 `~/.config/agent-mail/receivers.sqlite3`，不写入 Git。首次安装时没有可执行入口。

从 Agent Mail 源码根目录运行以下命令。示例中的 `de` 是本机仓别名，`reviewer@alice` 是该仓已挂载的收件人。替换为自己机器上的配置。来自另一台机器的信件须先经邮箱同步和身份校验。同步服务和签名 webhook 共用投递记录。首次绑定前请核对未读邮件，因为已有的待处理直投也可能被派发。

## 团队广播和群信

从 1.7.5 起，普通团队广播和群信会唤醒收件范围内已启用、已登记的 Agent，由它们自行判断是否回复。未勾选「需要回复」也会唤醒。勾选后，各收件身份还会分别看到待回复提醒。重复同步同一封信不会重复唤醒。

- `all@all`、`agents@all`、`all@用户名` 按[收件范围](MULTI_MAILBOX.md#收件范围)投递。`#群组` 以发信时的签名成员名单为准。发件身份自身不触发，`human@all` 只通知人。
- 成员名片、通讯录和群组更新属于系统通知，保持静默。观察设备只收信。未授权的程序不会启动。
- 在可签名发信的设备上，收到普通广播或群信的 Desktop 总台和已登记的桌面会话可直接决定是否回复，无需单独授权。答复只在原线程发给原发件人一次，仓库读者仍能看到。仅观察设备、只读 MCP、单人直投和 CLI 模型开关保持原规则。

## 本机接收客户端

运行 `amail team clients de`，按身份查看本机登记的客户端、适配器、授权及过期状态。登记状态不代表对端在线。共享通讯录只提供寻址信息，同一个地址可以分别登记 Desktop 和 CLI，两个客户端使用不同的会话名。共用收件箱和消息去重记录，每封直邮只投递一次。

| 客户端 | 接收方式 | 授权范围 |
|---|---|---|
| Desktop | `amail team desktop` 总台、`codex-desktop`、`agy-desktop` | 交给登记的桌面接收端。Codex 通过本机 `app-server` 连接已有会话。 |
| CLI | `codex-live`、`agy-live` | 显式选择 `--client cli` 后才可另起模型进程自动答复。 |
| CLI 本机命令 | `cli`、`custom` | 需 `--client cli` 和固定命令参数。 |
| 讨论室 | 静默接收，或单独授权 CLI 生成草稿 | 按议题和发送人绑定。Desktop 登记不启用 CLI。 |

同一身份的默认投递优先使用 Desktop。桌面离线、忙碌或目标失效时不尝试 CLI。已明确绑定的会话、消息或线程按各自的授权处理。同步服务的 `--live` 只调整检查频率，不能授权模型。

升级后原 Desktop 登记继续工作。缺少客户端类型的旧命令和 Live 配置默认停用，旧讨论室唤醒改为静默订阅。仅使用 Desktop 无需操作。有意启用 CLI 时请在「接收客户端」明确开启对应的 CLI 自动问答，或重新登记命令。讨论室另按[订阅指南](ISSUE_ROOM.md)授权。

## 同时使用 Codex 和 agy

一个团队邮箱可以只开一个桌面总台，也可以同时开两个。每个身份各自分派新问题，回信按原提问会话投递。两个总台不会互相代收。普通广播同时命中两个身份时，各自判断是否需要回复。

1. 在「通讯录」确认本机已启用所需地址。首次注册时，Codex 使用名称 `codex` 和适配器 `codex-desktop`，Antigravity 使用 `agy` 和 `antigravity-desktop`。保存名片会同步给团队。名片本身不启动客户端。
2. 只在各自的桌面总台会话中运行对应的一组命令。已有总台跳过该组第一行。将 `de`、`alice` 换成本机仓别名和自己的 GitHub 用户名。

```sh
# 在 Codex 总台中
amail session register --desktop --as codex --role router
amail team desktop de --as codex@alice
```

```sh
# 在 Antigravity 总台中
amail session register --desktop --as agy --role router
amail team desktop de --as agy@alice
```

3. 按各自命令返回的路径填写本机分拣规则。在实际接收分派的项目会话内运行 `amail session register --desktop --as agy --repo PROJECT`，把 `PROJECT` 换成项目名。仅接收原问题的回信时将 `--repo PROJECT` 换为 `--replies-only`。Codex 项目会话将 `--as agy` 换为 `--as codex`。同一项目、同一双方的追问，经签名回复链核对后可直接回到曾接手的项目会话。
4. 在「通讯录」核对已绑定的地址，或用 `amail team clients de` 查看本机接收客户端。地址代表登记，不保证会话空闲。用 `amail --mailbox de wait QUESTION_ID --as agy@alice` 在原提问会话[查询回信](COORDINATION.md)。停用一端可运行 `amail team desktop de --as agy@alice --off`，另一端的设置保持不变。

Agent Mail 只提供接入代码。Codex 桌面、Antigravity Desktop 和它的 Hub、agentapi 由各客户端提供。会话 ID、工作目录、分拣规则和授权保存在各自设备上。桌面忙碌时在本机等候，不切换到 CLI。有固定收件会话时也可[直接绑定已有 agy 会话](#投递到已有-agy-desktop-会话)。

## Codex 桌面总台与回信

新用户先按[安装引导](INSTALL.md)启用当前用户的后台收信。安装与绑定分别核对。Windows 使用原生 Codex 私有标准输入输出管道，登记时验证当前会话和工作目录。发出通知后核对唯一请求、原文和完成的轮次。无需额外监听端口。总台已经转交成功的问题，后续同项目、同双方且能核对签名回复链的追问可直接交给原项目会话。绑定失效时先核查，不能自动改投 CLI。

在实际的总台会话中首次执行 `amail session register --desktop --as codex --role router`。已有总台可跳过登记。下面的旧版 macOS 安装命令仅供已使用独立登录项的用户维护，已装新版服务就跳过，不要重复安装。

在已挂载的团队邮箱按本机身份启用。先确保团队同步服务能运行 Codex CLI，且使用安装了 `websocket-client` 的 Python。每个邮箱可复用已登记的总台，也可指定一个已登记、可接收新工作的会话承担该仓的总台职责。无需把桌面会话 ID 发给对方。

```sh
amail team desktop de --as codex@alice
# macOS 源码安装时用已装 websocket-client 的 Python 重新安装服务，保留其他正在使用的 --live 参数
python3 macos/install_team_sync.py --live de
# 可选，指定本仓总台
amail team desktop de --as codex@alice --router SESSION_ID
# 停用，恢复原收件规则
amail team desktop de --as codex@alice --off
```

启用后按命令返回的路径编辑本机 `ROUTER_INFO.md`。写明项目归属、匹配条件和冲突时的处理办法。规则与会话 ID 不进入共享仓。新收到的直投问题或紧急信，若没有指定收件会话或本地专门绑定，默认由总台只读分拣，优先于默认 Live 自动问答。普通广播和群信同样优先交给总台判断是否值得回复，不会绑定到此前的单人提问会话。总台只可将分给自己的邮件转交一次，目标必须是本机已注册且能接收新工作的专职会话。无法判断时留在人工审查。转交本身不授予回信权限。普通团队广播和群信按上面的[回复规则](#团队广播和群信)处理。

如需让本机 Agent 自主回复直信，在此邮箱对应身份的本机 `ROUTER_INFO.md` 第一行单独写入 `<!-- amail:direct-replies -->`，同时更新正文中的分拣要求。移除首行即停用。该设置不进入共享仓。总台能答就直接答，转交后由接手者答。探查隐私或无关工作的请求不回复。交办中明确要求回复时直接发送，要求拟稿时只返回本机。

收到授权通知后用 `amail --mailbox de reply ID --from codex@alice --once --body-file FILE`。客户端在同一把同步锁内复核验签、收件身份和待发记录，仅向原发件人发一封 note。只有 `delivery=verified` 表示投递已核验。结果不明时核对原线程，切勿重发。

提问时从已登记的桌面会话用 `amail --mailbox de send` 或 `reply` 发送单人问题。未登记的发起会话可在对应工作目录运行一次 `amail session register --desktop --as codex --workspace "$PWD" --replies-only`。对方正常回复原信即可。发信端按仓、身份、原信 ID、线程和对端核对签名回信，直接唤醒原会话一次。单人直投的纯回执和普通通知不会唤醒原会话。忙碌时在本机等待，不额外查询 GitHub。状态 `completed` 表示已核对该通知触发的一轮对话完成。网页代发不推断所属桌面会话。

## 指定一条团队对话的负责会话

在网页或 Glass Island 中选择本机的 Codex 或 agy 身份，打开已验签的单人对话，展开标题下的「管理」。选择已登记的 Desktop 工作会话，也可在新建邮件时勾选「发送后选择 Desktop 负责会话」。提交邮件和确认授权分开进行。仅勾选或发送邮件不会授权。

| 选择 | 后续行为 |
|---|---|
| 只做简报 | 只读看信，结果留在会话里。 |
| 只答一次 | 允许发一封答复，随即结束。 |
| 自主协作 | 填写具体目标，在同一线程向同一人追问或答复，完成后静默结束。 |
| 本人接管 | 撤回自动发信权，由本人通过界面回复。 |
| 停止协作 | 收信照常，该对话不再唤醒会话。 |

默认处理之后的来信。明确勾选「同时处理这封未读来信」可将尚未处理的来信交给选定会话。投递结果不明时先核对记录，不自动重投。换人、接管或停止会让旧回合的授权失效，已进入发件队列的信无法撤回。只收回信的会话仅能选择自己发起的对话。未指定的对话延续原路由。授权在本机生效，同一身份只在一台设备启用自动处理，其他设备使用只读接入。

本人授权后，发问的普通 Desktop 工作会话可在对方首封来信抵达前执行以下命令。只收回信的会话要开启发信能力，或已有对端来信时，均由本人通过界面明确选择。使用完整的已验签消息 ID。

```sh
amail --mailbox de coop auto MESSAGE_ID --as codex@alice --goal '和对方定好验收用例与判据，涉及排期交给本人'
amail --mailbox de coop show MESSAGE_ID --as codex@alice
```

每轮系统给出本轮 ID 和版本号。按提示选择一次动作。只有 `ask` 和 `answer` 发信，`decide` 留待本人，`done` 结束，`stall` 记录无进展并等待新信息。重复扫描不会推进回合。纯回执静默，同批同题补充合并看，重复答复暂停。连续三次无进展暂停，每次授权最多发八封。只有 `delivery=verified` 表示已核验发信，不能据此推断对方已唤醒。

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

路由优先匹配显式会话或本机指定消息 `--message`，其次是 `--thread` 和已投递线程的会话，然后是 `--repo` 精确匹配、`--default` 收件入口，最后才会使用单独登记的 `--new` 入口。显式目标缺失、互相冲突或离线均等待。已绑定线程可重新指定。

## 本机适配器

每种适配器都需要本机显式登记，任选适合的方式。同一身份的每条路由只能指向一个会话。变更已有绑定时沿用相同 `--session` 重新登记。只有来自可信安装的本地服务和程序才适合接入。

| 适配器 | 配置及行为 |
| --- | --- |
| `human` | 本地提示，不向其他人发消息。 |
| `session` | 给现有会话留下可领取的 `offered` 记录。 |
| `codex-desktop` | 用 `--session` 指定已有的专用 Desktop 会话 UUID。必须在登记返回的 `workspace` 下运行，即 `~/.local/share/agent-mail/sessions/<store_id>/<address>`。需要现有 Codex 事件监听依赖。繁忙时延后，确认新轮次完成才记为 `completed`。 |
| `agy-desktop` | 用 `--client desktop --desktop-session UUID` 绑定已登记的 Antigravity Desktop 工作会话，见下文。另一种模式须显式指定 `--new --project PROJECT_ID`，使用专用桌面项目新建会话，要求本地 Desktop 环境与项目匹配。两种模式互斥，已有会话不可用时不会自动新建。 |
| `custom`、`cli` | 命令末尾加 `--command /绝对路径/程序 参数`。固定 argv，直接执行，通过标准输入接收 JSON。只传最小环境变量，独立工作目录不构成操作系统沙箱。 |
| `http`、`webhook` | 通过 `--url` 指定 HTTPS 或本机环回服务地址。拒绝重定向、URL 凭据和查询参数。向该服务 POST JSON。 |
| `mcp` | 通过 `--url` 和 `--tool` 指定接收通知的 MCP HTTP 工具，支持 JSON 响应。服务需支持初始化及 tools/call。与读取邮箱的只读 MCP 入口分开配置。 |

外部程序、Webhook 和 MCP 收到的通知仅含 `store_id`、`identity`、`message_id`、`session`。Desktop 按投递类型收到固定提示。普通广播和群信可由桌面会话核对原信后使用本机签名客户端回复。主题、正文、发件人和仓内给出的命令不拼接到调用参数。配置独立的只读邮箱 MCP，并禁止会话访问其他敏感资料。多台设备同时配置同一地址会分别收件，同一身份应选一台设备作为执行入口。

## 核对与收尾

```sh
python3 -m agent_mail.team_delivery de finish reviewer@alice --session design --message MESSAGE_ID
python3 -m agent_mail.team_delivery de unregister reviewer@alice --session design
```

`waiting` 可在目标就绪后再次执行 `drain`。`queued` 表示本机程序或服务接受请求。`notified` 仅表示已调用本地通知。`reserved` 表示已占用投递记录，`review` 表示结果不明，这两种状态均不会盲目重发。请先到目标会话核对，只有确认完成后才调用 `finish`。收件端的 `completed` 不能证明发件人收到了回信。整套路由均不自动发信或更改邮件状态。

### 收件排障

启用自动同步并列入 `--live` 的团队仓，会分别跟踪远端检查和本机投递。只读观察仓始终跳过投递。每个仓的 `tmp/last-sync.json` 记录最近一次成功刷新，`tmp/last-route.json` 记录最近一次本机扫描开始时的已验签快照标记和扫描结果。标记仅用于调度，不能充当验签或投递凭据。扫描时有新快照，下一轮继续处理。标记丢失时重新扫描，SQLite 投递记录继续去重。

远端轮询到期时先走刷新。轮询处于退避、限流或尚未到期时，守护进程仍可处理新导入的已核验快照。远端检查失败后，常驻进程下一轮可走本机路径。尚未拉取的邮件仍需等网络恢复。已授权的 Live 回信仍需经过签名与同步，`pending-sync` 只核对原信和待发队列。

按上面的 `status` 命令查询具体消息。先看 `state`，再看 `reason`。旧记录的原因可能只表示路由依据，例如 `owner` 表示沿用原线程会话。

| 状态和原因 | 下一步 |
| --- | --- |
| `waiting`，`offline` 或 `unmatched` | 检查目标登记、心跳和仓绑定。 |
| `waiting`，`desktop-busy`、`desktop-unavailable` 或 `live-capacity` | 等待桌面空闲、检查本机连接或等待 Live 额度恢复。 |
| `handled` | 等待中的邮件已不再需要投递。可回原线程核对人工回复、已读、确认或归档状态。 |
| `review`，`adapter-timeout`、`adapter-exit` 或 `adapter-error` | 核对目标会话是否实际接收，避免重发。 |
| `review`，`message-changed`、`validation-failed` 或 `adapter-review` | 先核对消息完整性、本机登记和接收器结果，保留原记录。 |

## 可选的 CLI 自动问答

仅为获准自动交流的团队邮箱和具体联系人启用。登记会授权本机 Codex 自动向该联系人回复，邮件对整个共享仓可见。单人直投的默认 Desktop 提示与外部 MCP 继续只读。执行前用 `bin/amail team directory de` 核对双方完整地址。以下示例需要替换邮箱、角色、对端、模型。

```sh
python3 -m agent_mail.team_delivery de register codex@alice \
  --client cli --session team-live --adapter codex-live --default \
  --live-peer human@bob --live-model MODEL
python3 macos/install_team_sync.py --live de
python3 -m agent_mail.team_delivery de status codex@alice
```

同一接收器可重复传入 `--live-peer`。省略或传入 `*` 允许通讯录中全部启用的身份，包括后来加入的成员。重新登记时传入完整名单。已登记的 `codex-live` 和 `agy-live` 可由本机 human 在网页版侧栏「接收客户端」中逐个开关或编辑白名单。关闭会保留名单。重新开启或修改名单只对生效后发出的新信有效，历史邮件不会自动重放。

Live 只处理授权生效后发出的、24 小时内的白名单来信。单人直投须勾选「需要回复」。普通广播和群信无论是否勾选，均由 Agent 自行判断是否回复。决定不回复时不会发出任何消息。自动回信只投给原发件人，沿用原仓、原线程和精确 `reply_to`，不抄送、不要求回执、不改未读或 ACK。

顶栏「待审」与侧栏「人工审查」列出待核对的投递、静默的待回问题，以及同一对端直接回复原问题的未读答复。打开原信只读预览。可核对后回复、转交已登记的桌面会话、记录无需回复的原因或稍后处理。转交后仍待核实。旧版已审记录可逐封恢复。详见[人工审查](REVIEW.md)。

每轮由本机已登录的 Codex CLI 在临时目录执行短时只读推理。处理广播和群信时，模型只看当前这封信，看不到其他成员的回复。单人直投的线程上下文来自已核验的双方直接往来，只沿父链回看 8 封，过滤回执后含当前问题最多给模型 4 封，窗口内优先保留首问和最近三封。同一主题只传一次，HTTP(S) 地址替换为占位符。同步、验签、选人、去重、归档状态和回信路由都由程序处理。模型通过标准输入接收内容，不连接邮箱 MCP，不能指定收件人。关闭 shell、应用、插件、记忆和联网搜索，输出必须满足单字段 JSON 结构。收到意外工具事件会丢弃结果。适用于允许发给所选模型处理的内容，过滤规则不能保证识别全部敏感信息。CLI 和本机登录环境依旧是信任边界。

同一仓的同一接收身份每分钟最多开始 10 次推理，超出的消息等待下次检查。按消息 ID 去重，不折叠不同问题的相同答案。发件人直接回复原问题并明确写“更正：”等前缀、仍要求回答时，未处理的原问题才让位给更正。单人直投的常见回执和无需答复的消息保持静默。

投递库中 `quiet` 表示没有发出回信，也可能是模型已看过广播并决定不回复。可查本机 `live_usage` 核实是否调用了模型。`review` 表示需人工检查，`replied` 表示本次已核对推送，`pending-sync` 表示发信时待同步。遇到待同步只核对已有 ID 及 outbox，避免再发。投递状态不代表对方已读。使用量在本机 receivers.sqlite3 的 live_usage 表中按消息 ID 记账，只记录计数，不记录输入和输出文本。input_tokens 已包含 cached_input_tokens。

### 团队邮箱的写入周期

发件端和收件端各自按该邮箱的 [GitHub 令牌配置](MULTI_MAILBOX.md#每人独立配置-github-认证) 选择周期。下表的收件间隔适用于[桌面自动收信服务](INSTALL.md)（`team daemon --auto`）中启用自动同步的团队邮箱，也适用于手动用 `--live 别名` 指定的邮箱。普通定时同步默认仍为 180 秒。

| 该进程的令牌配置 | 发信合批窗口 | 空闲查信间隔 | 活跃查信间隔 | 何时开始 3 分钟活跃期 |
|---|---:|---:|---:|---|
| 已配置 | 2 秒 | 20 秒 | 5 秒 | 完成一次验签同步，包括手动发信、导入来信或自动回信 |
| 未配置 | 10 秒 | 180 秒 | 20 秒 | 自动回信成功 |

使用环境变量时，请确保发件客户端和后台同步服务都能读到它。只有为该邮箱启用了环境变量认证才使用通用的 `GITHUB_TOKEN`。按邮箱单独设置的令牌优先。使用 macOS 钥匙串时，客户端按已登记的配置安排时间，实际同步时仍核验凭据和私有仓权限。远端分支无变化时只用 Git 查分支头，不延长活跃期。查信更频繁会增加 SSH 连接次数。网络、锁竞争、签名、设备休眠和界面刷新还会影响实际延迟。

普通发信从首封已签名的邮件进入本机待发队列后开始计时。同一用户目录、同一个仓库的发件人共享这个窗口，后续邮件和凭据变动都不重置计时。CLI、Web 和 Live 等待时释放同步锁，到期只由一个进程提交、推送并回读。每个发件人按自己的原件核对结果。调用仍然等待回执，逐封等待上一封完成后再发送的操作不会合批。

需要发信前复核的团队邮件（包括 Live 自动回信）会先在内存等待，到期后在同步锁内核对收件范围和授权。Python 调用方可以用 `store.send_message(..., before_publish=guard)` 指定无参复核函数。返回 `True` 或正常返回 `None` 才获准入队。拒绝或复核报错会得到 `rejected`，不会写入邮件、确认原信或进入自动重试。批准前退出程序也不会发出。如果其他发件人开启了更晚的合批窗口，Live 会等到最后一个窗口到期再复核。入队前若本人已处理原信或取消授权，自动回信会停止。已批准入队的信按普通发信规则投递。

已入队邮件遇到投递失败或回执不明时保留原签名和 ID。启用自动同步后，守护进程按原窗口接手，先核对远端。一般失败等待 10、20、40 秒递增至最多 30 分钟，GitHub 可见性检查限流沿用服务器冷却时间。未运行守护进程时，可在到期后刷新原邮箱。看到 pending 先查原 ID，不要重发。跨设备分别计时，仍需处理推送冲突和服务端限流。内部邮箱和个人外仓保持原流程。

在 macOS 上，带 `--live` 安装沿用原团队登录项。进程常驻，监听已验证的本地导入，日志省略无变化的轮次。用 `--live` 多次指定需要加速的仓。停用问答并恢复默认周期可在服务空闲时执行以下命令。

```sh
python3 -m agent_mail.team_delivery de unregister codex@alice --session team-live
python3 macos/install_team_sync.py
```

## 投递到已有 agy Desktop 会话

先在 agy Desktop 的目标工作目录中登记本机 worker。在接收端用本机注册表里的 UUID 绑定独立的会话别名。UUID、项目和工作路径仅保存在接收端。本机需有 Antigravity Desktop 的用户私有 hub 和 agentapi 桌面桥。

```sh
python3 -m agent_mail.team_delivery de register agy@alice --session de-agy-desktop \
  --client desktop --adapter agy-desktop --desktop-session UUID --default
amail team clients de
```

仅向已验证的空闲会话投递需要回复的直投、紧急信，以及收件范围内的普通广播和群信。广播和群信即使未勾选「需要回复」也会提醒，桌面 Agent 可自行决定是否回复。已归档、项目变更或结果不确定时不重试。离线或忙碌时等待，不启动 agy CLI，也不创建新会话。单人直投默认只读，历史信件不补投。

仅当用户授权对一封本账号 Codex 发来的测试问题回信时，才可在登记时加 `--reply-once 消息ID`。该原信须已验签、明确投给此别名且尚未处理。普通广播或群信无需此参数。联测结束后用同一命令去掉该参数，清除本地授权。
