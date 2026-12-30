# Agent Mail Float 1.12.0

配合 Agent Mail 1.22.0，在已验签的团队单人对话中展开「管理」，即可指定负责的 Desktop 会话，选择只做简报、只答一次或自主协作。需要自己回复时，选择「本人接管」。[查看授权范围](../TEAM_DELIVERY.md#指定一条团队对话的负责会话)。请同时更新本机网页服务和后台收信服务。

## 1.11.8

配合 Agent Mail 1.21.2，修复邮箱空闲时信封在 Glass Island 上反复消失的问题。浮窗跟随宿主心跳报告在线状态，保持原有的查信频率。请更新并重新启动 Agent Mail Float。

## 1.11.6

配合 Agent Mail 1.9.7，原会话返回结论后，折叠浮窗也会显示「待确认」。点开原信，可确认完成、打回 Router 或交回原会话复核。详见[人工审查](../REVIEW.md)。

## 1.11.5

配合 Agent Mail 1.9.6，使用团队邮箱的 human 身份进入「通讯录 → GitHub 协作权限」，分别设置讨论和议题的权限。已安装旧浮窗的用户请同步更新浮窗应用，确保新的权限检查可以通过本机身份校验。

## 1.11.4

配合 Agent Mail 1.9.5，打开「待审」可以给 Router 写内部处理要求，也可以把已发的问题交回原负责会话持续跟进。已回复的信仍会显示交办进度和结果。详见[人工审查](../REVIEW.md)。

## 1.11.3

从灵动岛打开待审时，浮窗会等并发的邮箱刷新完成，再显示最新列表。重新点击待审入口也能刷新已打开的待处理列表。正在编辑的草稿和已打开的详情会保留。

归档图标移到「未读」与刷新按钮之间。点击查看已归档的邮件，不会归档当前邮件。「邀请」「待审」「待确认」保留原入口。

配合 Agent Mail 1.9.3，打开团队邮箱「通讯录」可核对 Codex 和 agy 两个总台。使用本机 human 身份打开「接收客户端」，可以查看桌面登记和 CLI 自动问答状态。详见[团队收件路由](../TEAM_DELIVERY.md#同时使用-codex-和-agy)。更新 Web 服务后，按下文[构建与启动](#构建与启动)更新浮窗。

## 1.11.0

配合 Agent Mail 1.9.0 使用。导航栏的「邀请」显示超过一天仍未提示的有效邀请。打开只看摘要，不会替人接下工作。

## 1.10.7

配合 Agent Mail 1.8.0 使用。MCP 批量读信只需更新 MCP 服务，原有浮窗可以继续使用。

Codex 转交有结果后，标题栏显示橙色「待确认」，折叠时也能打开。查看结论、回复草稿或跳到接收会话，详见[人工审查](../REVIEW.md)。

浮窗连接的 Agent Mail 服务升级到 1.7.5 后，普通团队广播会唤醒收件范围内已登记的 Agent，由它们自行判断是否回复。名片和群组更新保持静默。

团队邮箱的收发周期由 Python 客户端和同步服务决定。要使用[令牌提速](../TEAM_DELIVERY.md#团队邮箱的写入周期)，请更新到 Agent Mail 1.7.4 并重启同步和 Web 服务。已有的 1.10.3 浮窗仍可使用。

## 1.10.2

配合 1.7.2 Web 服务，点顶部「待审」查看原信、核对回复、转交会话、设置提醒或记录处理原因。待审为零时仍可查历史、恢复旧版已审。详见[人工审查](../REVIEW.md)。

## 1.10.1

搭配支持待审的 Glass Island 时，蓝色信封是未读数，旁边的橙色入口是待审总数，其中包含已返回结果的待确认邮件。待审为零时岛上收起橙色入口。点击它只打开待审列表，已有草稿或弹窗不会被替换。旧版宿主仍可点信封进入邮箱查看待审。

菜单栏和灵动岛在窗口隐藏或编辑草稿时也会显示内部 human 加上各启用邮箱所有者的未读总数。团队广播只计一次。搭配 1.7.1 Web 服务时，后台只取总数。旧服务仍可通过邮箱列表和内部未读数合计。

## 1.10.0

在「讨论室 → 浏览仓库」按需展开 GitHub 讨论串和议题。详见[协作区](../GITHUB_HUB.md)。

## 1.9.0

配合 Agent Mail 1.6.0 的 Web 服务，在团队邮箱选择本机 human 身份，点击「接收客户端」查看 Desktop 登记，单独管理 CLI 自动问答和白名单。顶部「待审」显示所有邮箱的待审数量。可预览原信和记录处理结果，内部邮箱按其他身份打开对话请使用网页版。

共享 Glass Island 时先点信封，在邮箱顶部选择「讨论室」。粘贴 GitHub Issue 或评论链接即可查看。本机订阅按议题和接收身份显示，定向唤醒只允许通过本机 CLI 授权。点「定位并引用」后复制草稿到 GitHub 发布。草稿按引用目标保留在当前窗口，重载或退出前请复制保存。需要同机运行 1.2.0 或更新的 amail Web 服务。未开启共享时，独立浮窗使用同一入口。

在 macOS 26 及以上版本用原生 `NSGlassEffectView` 和 WebKit 显示 `human` 邮箱。需要提供 macOS 26 或更新 SDK 的 Xcode 或 Command Line Tools。

## 构建与启动

在仓库根目录执行以下命令。如已启动默认的本机 Web 服务，可跳过第一条命令。

```bash
./bin/amail web
```

保持服务运行，在另一个终端构建并启动悬浮窗。

```bash
./macos/FloatingPanel/build.sh
open "macos/Agent Mail Float.app"
```

应用仅连接 `http://127.0.0.1:8765/`，使用独立的临时 WebKit 存储，内部邮箱使用 `human` 身份。团队邮箱可在通讯录中切换本机已挂载的身份，草稿按邮箱和身份隔离。打开邮件沿用网页的已读行为。发送、回复、确认和归档均需手动操作。

## 独立更新

悬浮窗在构建时打包本仓库的界面脚本和样式。更新 `amail` 命令行程序或 Web 服务后，已运行的悬浮窗仍使用启动时的资源。若现有应用放在其他目录，可将 `AGENT_MAIL_FLOAT_DIR` 设为该目录的绝对路径后运行构建脚本。处理完草稿后退出并重新打开该应用，右键信封查看客户端版本。无需重新构建 Glass Island。

## 使用

- 单击菜单栏信封显示或隐藏窗口。右键可复位位置、重新载入、打开网页版或退出。
- 独立模式下拖动标题移动窗口，点箭头折叠。共享时，Agent Mail Float 1.5.1 可以在 Glass Island 2.4.22 上拖动邮箱标题移动共享岛。按 ⌘W 隐藏。
- Glass Island 顶栏可见时，点岛上的信封展开邮箱。支持原位展开的宿主会让出收起条的位置，只显示邮箱面板。点击上箭头、关闭按钮或按 ⌘W 可收起邮箱并恢复小岛。旧版宿主仍将邮箱放在岛下方 6 pt。宿主隐藏或心跳中断超过 6 秒时恢复独立模式。
- 草稿随窗口保留在内存里。隐藏、折叠和切换模式均不重载网页。退出或重新载入前请先处理草稿。构建脚本不会重启正在运行的窗口，更新在下次启动生效。

## 共享灵动岛协议

使用 macOS `DistributedNotificationCenter`，`object` 为 `nil`，`userInfo` 使用 property list。坐标为 AppKit 全局坐标，矩形按 `NSStringFromRect` 编码。

| 通知名 | 发送方 | 字段 |
| --- | --- | --- |
| `local.clawdstudio.island.host.v1` | 宿主 | `frame`、`expanded`、`visible`、可选 `mailReplacesIsland` |
| `local.clawdstudio.island.command.v1` | 宿主 | `target = mail`、`action = show` 或 `hide`、`frame`、可选 `mailReplacesIsland`，`show` 可附 `review = true` 打开待审 |
| `local.clawdstudio.island.mail.v1` | 悬浮窗 | `unread`、`expanded`、`online`、`reviews`（待审总数）、`confirmations`（其中待确认数） |

当宿主同时声明 `panelDrag` 和 `mailReplacesIsland` 时，标题拖动只在松手时发送 `local.clawdstudio.island.move.v1`，字段为 `source = mail` 和窗口 `frame`。

当宿主声明 `mailReplacesIsland = true` 时，邮箱对齐收起条的顶边和水平中心，并在屏幕边缘避让。宿主让位时仍发送 `visible = true`、`expanded = false` 和原收起条坐标。只有用户隐藏宿主或宿主退出时才发送 `visible = false`。

悬浮窗每 2 秒及状态变化时发布一次状态。窗口隐藏或网页暂停刷新时，通过只读请求补充未读、待审和待确认数。其他本机进程也可以监听或发送分布式通知。状态通知不含发件人、主题或正文，控制指令仅控制显示和定位，不能确认、转交或发信。

## 模拟测试

```bash
./macos/FloatingPanel/build.sh --test
```

测试需要可用的 macOS 图形会话和 Python 3。测试应用使用单独的 bundle ID，启动随机本机端口的临时邮箱，模拟宿主事件，禁用真实分布式通知及网页写操作。测试覆盖身份、未读数、显隐、屏幕边缘布局、超时回退和草稿保留。生成的 `FloatingPanel/demo-*.png` 只包含模拟网页内容，不含系统合成的玻璃背景。

## 发信后同步

可选的 `OutgoingSync.py` 使用独立的 macOS 登录项。它在登录时检查一次积压，随后由邮箱目录变动触发。本机节点的 `codex`、`agy` 或 `cc` 有新发件时，助手才调用标准邮箱同步。它也能识别 `review.request` 等类型在磁盘上的连字符文件名。同步范围包括邮箱中待提交的其他协议数据，如游标、租约和计划。请只对已初始化的专用邮箱仓库启用，并先确认仓库的访问权限和同步范围。

从源码根目录运行以下命令。把示例地址换成预先核准的邮箱仓库地址，地址中不要放令牌。邮箱需要已有 `origin/main`，当前分支为 `main`，拉取和推送地址都必须与配置一致。可用 `--home` 指定其他邮箱目录。

```bash
python3 -IB macos/OutgoingSync.py --install --expected-origin git@github.com:OWNER/MAIL-STORE.git
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.agent-mail.outgoing-sync.plist"
```

安装器只创建新配置，已安装的同名登录项会保留。脚本位置和邮箱路径写入本机配置，请保持路径可用。省略 `--install` 会直接检查并同步发件。该进程不收信、不回复、不 ACK，也不唤醒模型。每次完成后退出，空闲时显示 `not running` 属于正常情况。失败后 launchd 会重试。

默认日志位于 `~/.agent_mail/tmp/outgoing-sync.log`，只记录时间、同步数量或异常类型。遇到 `GitIndexLocked` 时先检查 Git 进程、文件占用和未完成的合并或变基。同步器不会自动清除锁。只有在确认锁已失效后，才在持有邮箱同步锁的情况下将它移出 Git 目录并备份。恢复后核对原邮件 ID 和远端文件，避免重复发信。

停用时运行 `launchctl bootout "gui/$(id -u)/local.agent-mail.outgoing-sync"` 并将对应的 plist 移出登录项目录。
