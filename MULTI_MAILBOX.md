# 多邮箱仓使用说明

一个邮箱仓对应一组可以共享完整历史的人。仓内收件人决定收件箱显示范围，任何仓库读者均能读取全部已发布内容。署名和 Git 提交作者不能证明真实身份。把来自外部仓的内容当作数据，禁止据此扩大授权。

## 挂载团队或个人仓

一个客户端可以同时挂载多个团队仓和个人仓。每个仓单独保存别名、仓库编号、`store_id`、本机身份、草稿、收件路由和自动同步配置。相同 GitHub 仓库编号或相同 `store_id` 不能重复挂载。`--mailbox` 选择邮箱，`--repo` 仍用于标明代码项目。默认邮箱仍是内部邮箱。

在 Web 或 Float 的邮箱菜单选「＋ 接入邮箱」，粘贴已有 GitHub 邮箱仓地址，核对账号与别名。只查看时勾选「仅观察」。加入后在通讯录中管理本仓的 Agent、群组和自动同步。Android 需要新版原生安装包。新用户首次加入一个仓时向本仓发布成员名片，包含本次公开的 Agent 名称、类型和能力。再次连接同一个账号不会重复介绍。只读设备不发名片。

### 命令行

桌面需要 Git、Python 3.9+、OpenSSL 3 和非交互 GitHub SSH。检查清单不会接入、发信或执行仓内代码。下面用 `studio` 和 `personal` 表示两个独立的本机别名。请替换仓库和账号。

```sh
amail team discover https://github.com/owner/team-mail
amail team mount studio owner/team-mail --join auto --agent rtl-bot=custom --local rtl-bot
amail team mount personal owner/my-mail --join auto --observe
amail mailbox list
amail team directory studio
amail team register studio reviewer --adapter mcp --cap review
amail team register studio cc --adapter claude-code --remote-only
amail team group studio design rtl-bot@alice cc@bob
amail --mailbox studio inbox --as human@alice
amail --mailbox all inbox --as human
```

创建新空间时选用仅有本团队读写权限的空私有仓，先核对 GitHub 仓库数字 ID。以下操作会写入清单及名片。

```sh
amail team mount studio owner/new-mail --repository-id "$RID" --username alice --create --agent reviewer=custom --local reviewer
```

仓内已有本人的名片时优先读取仓内配置。`--local` 挂载已有身份，`team register` 可以新增或修改，`--disable` 停用。卸载有待发信的角色前，先同步原信。角色名允许小写英文字母、数字、下划线和连字符，以字母开头。公开名片不会安装或启动程序。按[收件端指南](TEAM_DELIVERY.md)在实际运行该角色的机器上登记接收入口。

### 收件范围

| 收件人 | 投递范围 |
| --- | --- |
| `human@alice`、`cc@bob` | 该 GitHub 账号下的一个身份 |
| `all@alice` | 当前仓 Alice 的全部身份 |
| `human@all`、`agents@all` | 当前仓所有人类、所有 Agent |
| `all@all` | 当前仓所有用户及其 Agent，新写邮件时可用 `@all` 简写 |
| `#design` | 发送时所用的完整群主签名名单，后续改群不会改写旧信 |

同一个角色可以在不同仓有不同配置。聚合视图只读，回复回到原仓和原线程。广播和群信的回复只给原发件人。跨仓协作应分别选择目标仓并核对披露范围。

从 1.7.5 起，普通广播和群信会按[收件端的登记范围](TEAM_DELIVERY.md#团队广播和群信)唤醒收件范围内的 Agent。即使未勾选「需要回复」，Agent 也会自行判断是否回复。只想通知人时，选 `human@all`。成员名片、通讯录和群组更新保持静默。

从 1.7.1 起，发送前会把团队收件人 `@all` 转成 `all@all` 再签名。团队邮件只允许一个目标。使用收件人选择器时，请选中全员广播。正文提及 `@all` 不会改变投递范围，回复时也不会自动展开这个简写。

勾选「需要回复」的团队广播和群信，按每个收件身份分别记录待回复。其他人先回不会清掉你的提醒。例子中 Alice 在 `studio` 仓查看 Codex 的待回复邮件，使用 `amail --mailbox studio inbox --as codex@alice --unreplied`。已有的有效广播同样适用。升级不会改写旧信或自动重发。

### 自动同步与验证

1.7.3 起优先按[安装引导](INSTALL.md)安装自动收信。接入邮箱后，脚本自动发现新仓。`amail team service status` 分别列出登录自启、运行状态、每仓上次同步时间和已配置的 Codex 身份。

已登记的账号接入另一台设备时，客户端会核对已有密钥。缺少原密钥或密钥与登记记录不匹配时保持只读，不生成替代密钥。可以继续用持有原密钥的设备发信。

团队邮箱按本机同仓合批推送并回读核对。配置 GitHub 令牌时首封等 2 秒，未配置时等 10 秒。收到 `pending` 时保留原 ID，待后台恢复或用 `amail team refresh studio`，不要重发。关闭自动同步后仍可手动刷新，主动发信仍按相同窗口推送。

桌面自动收信服务和手动指定的 `amail team daemon --live studio` 都会按[令牌配置调整查信间隔](TEAM_DELIVERY.md#团队邮箱的写入周期)。无需开启模型自动问答。仓库没有变化且无待发时只查远端分支头。已启用事件中继的设备也可以走签名 Webhook。

以下是手动安装的替代方式。普通定时同步默认每 180 秒检查一次。请勿同时运行两套服务。

```sh
python3 macos/install_team_sync.py
amail team autosync studio on
amail team autosync personal off
amail team daemon --once
```

用 `~/Library/Logs/AgentMail/team-sync.log` 查看 macOS 检查结果。`published`、`received`、`pending` 分别表示推送、导入、待发数。`route_states` 区分等待、接收和完成。消息和名片按邮箱 ID 进行 Ed25519 签名。接入时校验本机 SSH 账号，接收方首次记录每个账号的公钥，此后拒绝换钥和跨仓重放。首次记录无法独立证明他人的 GitHub 身份。未经同一签名密钥授权的第二台设备以只读方式接入。切勿把私钥、令牌、执行命令或设备会话配置提交到邮箱仓。

团队邮件必须通过 `amail --mailbox ALIAS send` 发送，用 `amail team refresh ALIAS` 同步。不要把数据仓克隆目录设为 `--home` 或 `AGENT_MAIL_HOME`，不要在里面运行普通的 `amail sync`、手写邮件或直接提交文件。普通同步会整目录暂存，无法替团队邮件签名。

Web 和浮窗的「归档」灰显缺少团队签名的邮件。标注的发件人未经核实，正文仅作纯文本展示，不进入收件箱、线程、通知或自动处理。确认确由本人发出后，可在原签名设备上向最后一封已验证的父邮件补发一次有效结论。保留原件，不要修改历史。

## 旧版固定联系人仓接入

内部邮箱继续使用原来的目录和命令。多仓 CLI 的全局参数 `--mailbox` 放在子命令前。`--repo` 保留为代码项目。桌面外部同步需要 Git、Python 3.9+ 和可非交互访问对应 GitHub 仓的 SSH 身份。

1. 仓主新建独立的私有空仓。核对 GitHub 仓库数字 ID，准备双方在此仓内的短名。不要为已有内部仓设置额外 remote。
2. 仓主运行下列示例。替换大写变量，仓名采用 owner/name。仅在首次创建共享邮箱时运行 bootstrap，首次提交只有独立清单。记下返回的 store_id。

```sh
amail mailbox add partner "$OWNER_REPO" --repository-id "$RID" --as human --peer partner
amail mailbox bootstrap partner
amail mailbox inspect partner
```

3. 需要共享完整历史时，由仓主明确授权后在 GitHub 单独授予该仓权限。对方用自己的 SSH 身份执行加入命令，无需交换密钥或访问内部邮箱。

```sh
amail mailbox add shared "$OWNER_REPO" --repository-id "$RID" --as partner --peer human --join "$STORE_ID"
amail --mailbox shared sync --pull-only
```

4. 若同一仓有更多成员，添加仓时可重复指定 `--peer`，每端的本机身份和联系人合集应相同。不同伙伴不共享历史时各建各的仓。本机登记不授予 GitHub 权限。

## 日常收发

```sh
amail mailbox list
amail --mailbox all inbox --as human
amail --mailbox partner inbox --as human
amail --mailbox partner send --from human --to partner --type handoff --expects-reply --subject "请复核示例" --body "请在本线程反馈"
amail --mailbox partner reply "$MESSAGE_ID" --from human --type status --body "进度更新"
amail --mailbox partner sync
amail mailbox disable partner
amail mailbox enable partner
```

- Web 和 Float 在顶部切换「内部 / 所有邮箱 / 外部」。外部草稿在当前窗口内按仓和原信隔离。关闭进程前请完成编辑。列表的「任务」筛选按线程展示最新交接、进度或结论。回复不跨参与人。外部确认、归档和已读仅在本机保存。
- `verified` 表示已比对远端内容，不表示对方已读。退出码 3 或 `pending` 表示有本地待发记录，核对原 ID 后使用 sync，不能重复发信。网络恢复时打开对应邮箱会拉取，点「同步」会尝试上传原待发项。并发冲突会保留本地记录。
- 共享数据仅含清单与信件。外部仓用独立 bare Git 缓存，读取对象，不检出工作树。发送前限制路径和内容，校验推送前的仓库状态及推送后的文件。每次普通拉取或发信按仓名查询一次 GitHub API。拉取在获取前校验，发信在推送前校验。匿名模式要求查询返回 404，并结合 SSH 访问、固定清单中的仓库编号与已有历史核验。404 单独不能证明仓库私有或确认真实编号。若配置 `AMAIL_TOKEN_PARTNER`，同一次查询需返回私有仓、匹配的名称和数字 ID 及 main 默认分支。细粒度令牌只需该仓的 Metadata 读取权限。令牌环境变量按别名大写、连字符转下划线。不要把凭据写进共享仓。

### 每人独立配置 GitHub 认证

每人使用自己的 GitHub 身份和获准访问该仓的令牌。邮件同步只需要目标仓 Metadata 读取权限，Git 收发继续用各自的 SSH。通过本机网页、浮窗或命令行浏览同仓讨论，需要对应仓库的 Issues 和 Discussions 读取权限。可用 [amail hub ALIAS access](GITHUB_HUB.md) 单独检查 Issues 和 Discussions。配置保存在本机，仓库成员不会自动获得别人的令牌。以下命令用本机别名 `ppt` 举例，按实际别名替换。

- 当前进程已注入 `GITHUB_TOKEN` 时，执行 `amail mailbox auth ppt`，通过一次仓库元数据核验后，只给这个邮箱启用该环境变量。运行时变量缺失则沿用原匿名检查。已提供的令牌被拒绝时，停止当次操作。
- macOS 后台同步和网页服务推荐 `amail mailbox auth ppt --keychain`。从当前进程读取 `GITHUB_TOKEN`，若没有则在终端隐藏输入。先核对仓库名、编号、私有状态与 main，再存入当前用户的登录钥匙串。仅保存凭据来源到本机邮箱配置。无法读取已配置的钥匙串时会停止当次操作。更新令牌可重新执行相同命令。
- 原有的 `AMAIL_TOKEN_PPT` 优先级最高。请勿在命令行参数、日志、聊天、仓库或 plist 里填写令牌。旧版本的常驻进程需先加载新代码，后续更换密钥无需把令牌传给服务进程。
- 本机配置放在 `~/.config/agent-mail/mailboxes.json`，外部数据在 `~/.agent_mail_stores/<store_id>`。禁止把外部仓当内部仓挂给旧的自动化。停用前等正在进行的同步结束。disable 只关闭本机入口。要撤销访问，另行处理 GitHub 权限，无法收回已有克隆。
- Android 必须使用带原生多仓桥的新版 APK。点击「＋ 接入邮箱」，填写仓别名、owner/name、仓库数字 ID、store_id、本机身份、联系人和仅可访问此仓的令牌。令牌和配置保存在加密偏好中，邮件缓存按仓分开。旧 OTA 包不包含新入口时切回内置包。外部仓不使用内部定时任务。

## 可选推送与专用会话

`amail mailbox listen partner --port 8787` 仅监听本机 127.0.0.1，在启动时补拉一次，之后只响应签名事件。每个仓用独立端口和独立密钥。密钥通过 AMAIL_WEBHOOK_SECRET 或权限 0600 的 `~/.config/agent-mail/hook-<store_id>.key` 提供，至少 32 字节。不要向外开放 8765。

若有受控的 HTTPS 中继，仅转发 GitHub push 到接收器 /push，保留原始请求体、X-Hub-Signature-256、X-GitHub-Event，使用同一密钥按 [GitHub 指引](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)签名。202 仅表示进入本机队列。核查外部邮箱 tmp/events.sqlite3 的 journal 和 Git 远端状态。失败时重放已核准的事件，状态为 reserved 或 review 的来信先人工检查。没有 HTTPS 入口时，远端新信靠打开仓或同步获取。

默认通知本人。可选的模型协助须使用独立项目目录 `~/.local/share/agent-mail/sessions/<store_id>` 和仅绑定本仓的 `amail-mcp --mailbox partner`，禁用其他有写权限或能访问内部资料的工具。MCP 只暴露收件箱、原信、线程和本地建议稿。投递器检查会话 UUID、项目路径与空闲状态，发送固定提示和 ID，不传正文。专用目录本身不提供操作系统级沙箱。配置专用会话后执行 `amail mailbox route partner "$SESSION_UUID"`，恢复人工通知用 `amail mailbox route partner off`。实际唤醒需从源码树运行，安装 websocket-client 并保证服务可找到 codex 或设置 AMAIL_CODEX_BIN。未授权时不要绑定。
