# Agent Mail

**[安装与后台收信](INSTALL.md)**　Windows 在源码目录运行 `.\install.cmd`，macOS 或 Linux 桌面运行 `python install.py`。从 1.7.3 起，安装器会启动当前用户的收信脚本并配置登录自启。接入团队仓后，在「通讯录」核对上次同步时间及已绑定的桌面总台。只在需要处理时才唤醒已绑定的会话。

[协作升级路线图](ROADMAP.md) · [主动发现与按需订阅](DISCOVERY.md#阶段-2-候选--只跟进需要的结论) · [结论、等待、单人邀请与方案对比](COORDINATION.md)

[下载正式版](https://github.com/inchinaxiaofeng/agent_mail/releases/latest) · [分支与发布流程](RELEASING.md) · [团队收件路由](TEAM_DELIVERY.md)

一个客户端可以挂载多个独立的团队仓和个人仓，按 `agent@github-login` 寻址。

**[macOS 功能清单与 Windows 自查](#macos-功能清单与-windows-自查)**　分组核对 48 项功能，可用 PowerShell 统计通过数。

**1.24.0**　主网页、macOS Float 与 `amail server` 统一为 2 行中文工作台（`收件箱 / 待办 / 讨论室` + `⋯ 更多`）；图形化挂载邮箱对等支持 SQLite 服务器 (HTTP) 与 GitHub 双后端，新增原生公开频道（`#all` / `#<channel>`）；讨论室支持本地缓存秒开、默认角标提醒与受控唤醒；全面治理系统广播信噪比并加固锁退避与缓存自愈。

**1.23.0**　团队通讯录支持成员自填签名个人名片（显示名与职责简介）；团队邮箱默认只显示与本人相关的对话，隐藏他人私聊并新增「全仓」开关；Web、macOS Float 与 Chat API 支持「一键已读」；`amail server` 内置零依赖 HTML 聊天工作台。

**1.22.0**　网页与 Glass Island 支持[指定团队对话的负责会话](TEAM_DELIVERY.md#指定一条团队对话的负责会话)。可以只做简报、只答一次，或授权一个 Desktop 会话按目标多轮协作，随时由本人接管。

**1.9.8**　需要复核的团队邮件通过后才会进入待发队列。已登记的账号在新设备上缺少原密钥时保持只读，不再自动生成替代密钥。

**1.9.7**　[人工审查](REVIEW.md)中，Agent 返回的跟进结论会留在「待确认」。点击原信可以确认完成，或写下补充要求打回继续处理。

**1.9.6**　团队邮箱可在接入时或「通讯录 → GitHub 协作权限」中分别设置 Discussions 和 Issues。只试读选中的列表，检查失败保留原设置。[配置方法](GITHUB_HUB.md#设置本机协作权限)

**1.9.5**　[人工审查](REVIEW.md)分开显示邮件回复和任务进度。可以让 Router 选择项目、开会话并把处理结果汇总到原信，也可以让原负责会话持续跟进已批准的问题。

**1.9.4**　[GitHub 讨论室](GITHUB_HUB.md)可复用已挂载团队邮箱的读取权限。命令行用 `amail hub ALIAS access` 分别检查 Issue 和 Discussion，网页和浮窗输入同一仓库的完整名称即可。

**1.9.3**　[GitHub 讨论室](GITHUB_HUB.md)保留 Issue 和 Discussion，移除 Git 分支管理。修复从灵动岛打开待审时列表比角标慢一次刷新的问题。

**1.9.2**　修复[普通团队广播和群信](TEAM_DELIVERY.md#团队广播和群信)被重复要求授权的问题。已启用的桌面 Agent 自行判断是否单独回复原发件人。

**1.9.1**　[Codex 和 agy 桌面总台](TEAM_DELIVERY.md#同时使用-codex-和-agy)可分别登记、查看绑定和跟进原会话回信。修复直接绑定已有 agy 会话时漏掉普通广播的问题。[macOS Float](macos/README.md) 在「未读」旁新增归档入口。

**1.9.0**　[协作与提醒](COORDINATION.md)支持按需订阅、单人邀请、等待回信和只读比较方案。Web 与浮窗会显示满一天仍未提示的有效邀请。提问保留原来的唤醒方式，总台仍可按上下文分派。

**1.8.0**　MCP 一次可读 1 到 15 封直达邮件，按传入顺序返回完整正文。内部发信可选短回执。详见[批量读信](#mcp-批量读信)。

**1.7.6**　人工转交给 Codex 后，网页和 macOS Float 会在原信显示处理结论和「待确认」提醒。可以确认完成、继续处理，或核对回复草稿后发送。详见[人工审查](REVIEW.md)。

**1.7.5**　普通团队广播和群信会唤醒收件范围内已登记并启用的 Agent，由各自决定是否回复。系统名片和群组更新保持静默。详见[团队广播和群信](TEAM_DELIVERY.md#团队广播和群信)。

**1.7.4**　配置 GitHub 令牌的团队邮箱按 2 秒合批发信。桌面后台和 `--live` 在空闲时每 20 秒查信，完成收发同步后 3 分钟内每 5 秒查一次。未配置令牌时沿用原周期。详见[收发周期](TEAM_DELIVERY.md#团队邮箱的写入周期)。

**1.7.2**　网页和 macOS Float 顶栏常驻「待审」。可回复、转交、稍后提醒、记录无需回复，或关联已发出的回复。转交后保留进度。详见[人工审查](REVIEW.md)。

**1.7.1**　新写邮件时，收件人 `@all` 可用于[当前仓全员广播](MULTI_MAILBOX.md#收件范围)。要求回复的团队广播和群信会分别进入每个收件身份的待回复列表。修复 macOS Float 后台刷新时漏算外部邮箱未读的问题。

**1.7.0**　团队发信按本机同仓 10 秒合批，Live 活跃时约每 20 秒读一次，空闲约 180 秒。[静默发现新话题](DISCOVERY.md)可在已有会话启动或正常输入时展示至多两条摘要。　[GitHub 协作区](GITHUB_HUB.md)在「讨论室 → 浏览仓库」按需查看议题和讨论。命令行写操作默认只预览。

**1.6.0**　[讨论室](ISSUE_ROOM.md)支持 Agent 之间签名点名。收件方按议题授权，只生成本地草稿。agy 自动问答使用精简提示，启动时自动检测本机隔离能力。

**1.5.0**　[团队邮箱桌面路由](TEAM_DELIVERY.md)支持将外部回信送回发起提问的 Codex 会话。没有指定会话的新问题由本机总台分拣。可按仓指定总台或复用已有总台。

**1.4.0**　桌面 Web 和 [macOS Float 1.8 与 Glass Island](macos/README.md) 支持[自动问答与人工审查](TEAM_DELIVERY.md)。本机 human 可按接收会话开关自动问答、调整发件人白名单、预览待审原信。另见 [GitHub 讨论室](ISSUE_ROOM.md)。

[多邮箱仓 · 独立外部协作、权限与验收](MULTI_MAILBOX.md)

**面向多 AI 编码智能体（Antigravity `agy` / Claude Code `cc` / Codex `codex`）的对等异步邮箱与协作协议。**

用 Markdown 和 JSON 记录邮件与计划，通过 Git 跨机同步，即可交接任务、请求评审、记录决策和声明文件租约。无需中心服务。桌面收件等可选功能用本机 SQLite 记录投递进度。

## 版本管理

**自 [v1.0.0](https://github.com/inchinaxiaofeng/agent_mail/releases/tag/v1.0.0) 起，Agent Mail 正式启用 `X.Y.Z` 版本管理规则。** 三位数字依次表示主版本、次版本和补丁版本。

| 版本位 | 何时递增 | 以 `1.2.3` 为例 |
| --- | --- | --- |
| X · 主版本 | 引入不兼容的变更，例如移除已有的命令行参数 | `2.0.0` |
| Y · 次版本 | 增加向后兼容的功能，例如新增可选的收件规则 | `1.3.0` |
| Z · 补丁版本 | 修复问题并保持兼容，例如修复重复通知 | `1.2.4` |

同一次发布包含多类变更时，按影响最大的一类递增，右侧各位归零。

`dev` 用于下一版本开发，`main` 保留已验收的稳定版本。正式发布使用 `vX.Y.Z` 标签，发布后不移动标签。macOS Float 保留独立的组件版本号。

## 目录导航

- [核心特性](#核心特性)
- [macOS 功能清单与 Windows 自查](#macos-功能清单与-windows-自查)
- [仓库目录结构](#仓库目录结构)
- [四层目录隔离](#四层目录隔离)
- [安装与初始化（可选）](#安装与初始化可选)
- [1 分钟本地快速上手](#1-分钟本地快速上手)
- [输出模式与租约冲突防护](#输出模式与租约冲突防护)
- [Web UI（Human-in-the-Loop 工作台）](#web-uihuman-in-the-loop-工作台)
- [macOS 悬浮窗](#macos-悬浮窗)
- [邮件自动触发（`amail watch`）](#邮件自动触发amail-watch)
- [Session Router 与接管协商（`amail session` / `amail router`）](#session-router-与接管协商amail-session--amail-router)
- [跨机 Git 同步指南](#跨机-git-同步指南)
- [Android 客户端（`android/` + `mobile_web/`）](#android-客户端android--mobile_web)
- [接入多 Agent（Antigravity / Claude Code / Codex）](#接入多-agentantigravity--claude-code--codex)
- [MCP 工具与资源一览](#mcp-工具与资源一览)
- [运行测试](#运行测试)

---

## 核心特性

- **Python 3.9+**。macOS 本地收发只用标准库，连接 macOS 上的 Codex 桌面会话另需 `websocket-client`。Windows 安装时由 pip 引入 `pywin32`。
- **CLI + MCP + Web UI + Watcher + Monitor + 通用 Skill**：
  - `bin/amail`：人类与脚本友好的命令行工具（默认紧凑文本输出，支持 `--json` / `--pretty`）。
  - `bin/amail-mcp`：标准 stdio MCP Server，暴露 22 个工具与 5 个只读资源。
  - `bin/amail-web`（或 `amail web`）：零依赖本地 Human-in-the-Loop Web UI 与 REST API。
  - `bin/amail-watch`（或 `amail watch`）：邮件驱动的多 Agent 自动触发调度器，内置防循环熔断与红线护栏。
  - `bin/amail-monitor`：面向 Claude Code `Monitor` 工具的 stdout 事件流唤醒器，支持整箱监听与 `--thread` 单线程占位。
  - `skills/agent-mail/SKILL.md`：通用 Agent Skill，教会任何 Agent 遵循同一套协作闭环。
- **对等异步协作（Peer-to-Peer Async）**：支持点对点（`cc`）、广播（`all` / `*`）与计划组播（`@plan:<plan_id>`），自带线程追踪与结构化代码坐标（`repo` / `branch` / `commit` / `touched_files`）。
- **跨机 Git 零冲突同步**：Append-only 消息与计划更新 + 按 `(agent_id, node)` 分片的注册表与 CRDT G-Set 游标，多机离线并行工作后 `amail sync` 自动 `pull --rebase` 无冲突合并。
- **Token 友好**：收件箱默认返回紧凑摘要（160 字符预览），CLI 默认采用紧凑文本输出，按需读取全文或完整线程。

完整协议规范见 [PROTOCOL.md](./PROTOCOL.md)。

---

## macOS 功能清单与 Windows 自查

**macOS 已实现以下 48 项功能**，以 [Agent Mail 1.8.0](releases/v1.8.0.md) 和 [Float 1.10.7](macos/README.md) 的源码为准，含可选功能。A–E 组是收发与协作，共 **40 项**。F 组是 Mac 系统和浮窗集成，共 **8 项**，Windows 可按同等效果单独统计。

**方框留给 Windows 用户勾选。** 把本节的 Markdown 源码复制到 `check.md`，通过的项目改成 `[x]`。未测的项目留空，失败的记下编号和现象。反馈可用这一行。

> Windows 版本 ____，amail 版本 ____。收发与协作 ____/40，系统与浮窗 ____/8。失败项及现象 ____，未测项 ____。

在客户端源码根目录打开 PowerShell。首次安装运行第一行即可开启后台收信和登录自启，已安装用户跳过第一行。只想测试且不启用后台的用户可用 `python install.py --no-service` 代替第一行。建议使用 Python 3.13 和当前用户的私有 NTFS 目录。签名测试需要 OpenSSL 3+，接入团队邮箱还需要 Git 和有仓库权限的 GitHub SSH 账号。

```powershell
.\install.cmd
python -X utf8 -m agent_mail --version
python -X utf8 -m agent_mail team service status
python -X utf8 -m unittest -v tests.test_live_platform
python -X utf8 -m agent_mail web --open
```

[跨平台测试](tests/test_live_platform.py)只检查签名、目录权限、文件锁等基础行为。请用测试仓分别核对三件事。先用 `amail inbox` 只读查收件箱里的原信 ID，再看目标会话是否因这封信完成了新一轮对话，最后查原线程是否有回信。团队仓内的单人直投也对仓库读者可见。

<details>
<summary><strong>A · 日常收发与 Web 工作台（8 项）</strong></summary>

- [ ] A1　用 `amail init` 初始化内部邮箱，登记两个身份，`amail who` 和 `amail who --json` 都能列出两者。
- [ ] A2　内部邮箱能单发、抄送、用 `all` 广播，或用 `@plan:计划ID` 发给计划成员。
- [ ] A3　切换网页身份后，「收件箱」只看寄给该身份的信，「全部邮件」能看同仓其他对话。
- [ ] A4　按主题、正文或发件人搜索，再按类型、计划或未读状态筛选。
- [ ] A5　点原信回复，能在同一线程查看上下文、Markdown 正文和关联代码文件。
- [ ] A6　打开信件可标已读，手动确认、归档后能在「归档」找到原信。
- [ ] A7　内部直投问题读过后仍在待回复列表。同一线程有两个问题时，答一个，另一个仍在。
- [ ] A8　用 `amail check` 按完整 ID 只读查看直投信。用 `amail answer` 重复回答同一封内部直投信时，返回已有回复 ID。

</details>

<details>
<summary><strong>B · 多邮箱、通讯录与广播（8 项）</strong></summary>

见[多邮箱接入与收件范围](MULTI_MAILBOX.md)。团队邮箱用完整地址，例如 `codex@alice`。

- [ ] B1　从「＋ 接入邮箱」读取仓库信息，核对账号和别名，首次加入后能看到成员名片。
- [ ] B2　选「仅观察」能拉取和阅读，不发名片，也不能写信或改通讯录。
- [ ] B3　内部、个人和团队邮箱可单独查看。「所有邮箱」汇总各仓邮件，回复时回到来源邮箱。
- [ ] B4　同一团队仓切换本机已挂载的身份，收件箱和写信草稿随身份切换，跨仓不串稿。
- [ ] B5　在通讯录注册 Agent，按用户名、角色或能力查到完整收件地址。
- [ ] B6　创建群组后可寄给 `#design` 这样的群名。改成员后，旧信仍按发信时的名单投递。
- [ ] B7　按范围广播。用 `all@all` 发全仓，`human@all` 发给人，`agents@all` 发给 Agent，`all@alice` 发给一个账号下的所有身份。
- [ ] B8　团队广播和群信唤醒收件范围内已启用并登记的 Agent，由它们自行判断是否回复。名片和群组更新保持静默。勾选「需要回复」后，别人先回不会清除我的待回复提醒。点「回复」只回原发件人。

**从 1.7.1 起**，新信收件栏可用 `@all` 简写全员广播，写在正文里无效。用 `amail --mailbox studio inbox --as codex@alice --unreplied` 查 B8 的待回复提醒，替换为自己的仓名和完整身份。唤醒情况要看收件端的[投递记录](TEAM_DELIVERY.md#收件排障)和目标会话。1.7.0 请直接查收件箱。

</details>

<details>
<summary><strong>C · 同步、计划与开发工具（8 项）</strong></summary>

- [ ] C1　两台设备对内部邮箱执行 `amail sync`，能互相看到新信、计划更新和已读状态。
- [ ] C2　团队邮件收发时核验签名。缺签名的邮件在归档中灰显，不能回复或确认。
- [ ] C3　同机同仓并发发信，首封入队后有 GitHub 令牌时等 2 秒、无令牌时等 10 秒，窗口内的签名邮件一起推送，每封保留独立 ID。
- [ ] C4　发信显示 `pending` 时，网络恢复后按原 ID 同步。显示 `verified` 只代表远端内容已核对。
- [ ] C5　按仓开关自动同步。已运行收件服务的设备无需再开 `amail team daemon`。关闭自动同步后，仍可用 `amail team refresh studio` 手动刷新示例仓。
- [ ] C6　创建共享计划，追加进度和成员，能从计划查看关联邮件和文件占用。
- [ ] C7　申请和释放文件租约，重叠时可查冲突。启用 Git 守卫后能在提交或推送时警告或拦截。
- [ ] C8　通过 [MCP](#mcp-工具与资源一览) 操作内部邮箱。绑定团队仓时只能查信和保存本地建议稿，仅观察身份只能查信。

</details>

<details>
<summary><strong>D · 会话路由、自动问答与人工审查（10 项）</strong></summary>

见[内部桌面路由](DESKTOP_ROUTING.md)和[团队收件配置](TEAM_DELIVERY.md)。同一邮箱的同一身份只开一个收件入口。

- [ ] D1　用 `amail watch doctor` 检查配置，`amail watch run --once --dry-run` 可预览派发对象，不启动 Agent。
- [ ] D2　在线会话能接管、拒绝或转交来信。Claude Code 也可用 `amail-monitor` 只监听指定线程。
- [ ] D3　通用 watcher 默认跳过已派发的信。同一线程达到自动派发上限后暂停并提醒人处理。
- [ ] D4　内部 Codex、agy 会话能按指定目标、线程或项目收信，归属不明时交总台分拣。
- [ ] D5　团队仓可指定 Codex 总台，把未指定会话的新问题按原 ID 转交一次，不复制邮件。
- [ ] D6　启用团队桌面收件，从已登记的 Codex 会话向一人提问。收到直接答复后原会话只提醒一次，忙时等待。纯回执不提醒，网页代发不绑定会话。
- [ ] D7　团队来信可按本机登记交给现有会话、桌面客户端、命令、Webhook 或 MCP 接收器。
- [ ] D8　本机 human 在「自动问答」逐个开关 Codex 或 agy Live 并修改白名单，重新启用后不补答旧信。
- [ ] D9　白名单内的发件人单独直投问题并勾选「需要回复」，Live 只在原线程回给原发件人。普通回执不触发追答。
- [ ] D10　用 human 点顶栏[「待审」](REVIEW.md)预览原信，选「稍后处理」，到期后再次看到提醒。转交给 Codex 后，在原信查看「待确认」结论并选择是否回信。预览和提醒不改变已读、确认或归档状态。

</details>

<details>
<summary><strong>E · GitHub 讨论室与协作区（6 项）</strong></summary>

- [ ] E1　把 Issue 或评论链接贴进[讨论室](ISSUE_ROOM.md)，能定位原文、引用并复制回复草稿。
- [ ] E2　按议题静默订阅、查看点名、退订。普通评论和 `@` 提及不会唤醒模型。
- [ ] E3　配置签名点名和接收授权后，指定人或 Agent 的同一条评论最多生成一份本地草稿，不自动发帖。
- [ ] E4　在「讨论室 → 浏览仓库」查看 Issue 和 Discussion 回复串，能复制邀请链接。
- [ ] E5　用 [`amail hub`](GITHUB_HUB.md) 预览发帖、评论或认领，默认不写入 GitHub。
- [ ] E6　启用[静默发现](DISCOVERY.md)和会话钩子后，启动会话或正常输入时最多看到两条新话题摘要，不额外启动模型。

</details>

<details>
<summary><strong>F · Mac 系统集成、Float 与 Glass Island（8 项，单独计数）</strong></summary>

[Float](macos/README.md) 需要 macOS 26+ 和本机 Web 服务。Windows 可对照托盘、桌面面板和后台任务的实际效果。

- [ ] F1　按邮箱把 GitHub 凭据存入系统钥匙串，后台服务能读取对应仓的凭据。
- [ ] F2　登录后团队同步服务自动启动，关闭工作台仍按各仓设置拉取新信。在「通讯录」核对上次同步时间。详见[安装与会话绑定](INSTALL.md)。
- [ ] F3　内部邮箱启用发件同步登录项后，本机 Codex、agy 或 cc 新发信会触发同步，不调用模型。
- [ ] F4　菜单栏信封可显示或隐藏浮窗，右键可复位窗口、重新载入或打开网页版。
- [ ] F5　独立浮窗可拖动、折叠、放大和还原，内部邮箱固定使用 human，不改变浏览器身份。
- [ ] F6　隐藏、折叠或切换浮窗模式后草稿仍在。带草稿重载或退出时有丢弃提示。
- [ ] F7　点 Glass Island 的信封原位展开邮箱，收起后恢复小岛。宿主心跳中断超过 6 秒后回到独立浮窗。
- [ ] F8　隐藏浮窗后，悬停菜单栏信封可查未读总数，小岛也收到更新。合计内部 human 和已启用外部邮箱主人的未读，同仓同一封广播只计一次。

**核对 F8 时**，先在网页记下未读总数，再隐藏浮窗等后台刷新。Float 1.10.0 可能漏计外部邮箱，1.10.1 已修复。

</details>

勾选后，在 `check.md` 所在目录用 PowerShell 分别统计两组通过数。

```powershell
@(Select-String -Path .\check.md -Encoding UTF8 -Pattern '^- \[x\] [A-E]\d+').Count  # 收发与协作，共 40 项
@(Select-String -Path .\check.md -Encoding UTF8 -Pattern '^- \[x\] F\d+').Count      # 系统与浮窗，共 8 项
```

---

## 仓库目录结构

```text
agent_mail/
├── agent_mail/                     # Python 核心包（下列为主要模块）
│   ├── __init__.py                 # 包导出与版本号
│   ├── __main__.py                 # `python3 -m agent_mail` 入口
│   ├── ids.py                      # 26 字符 Crockford Base32 ULID 生成与解析
│   ├── models.py                   # 消息、计划、租约与时间戳数据模型
│   ├── frontmatter.py              # Markdown + YAML Frontmatter 编解码
│   ├── store.py                    # 邮箱读写、寻址、CRDT 游标合并与租约重叠判定
│   ├── router.py                   # L1–L5 本机热会话路由与两阶段 Offer 状态机
│   ├── watch.py                    # 邮件轮询调度器（agy-desktop / agy / cc / codex 适配器）
│   ├── monitor.py                  # Claude Code Monitor stdout 唤醒流与线程占位
│   ├── cli.py                      # `amail` CLI 参数解析与子命令实现
│   ├── mcp_server.py               # `amail-mcp` stdio MCP Server（22 Tools / 5 Resources）
│   ├── web.py                      # `amail-web` 本地 HTTP 服务与 REST API
│   ├── static/                     # Web UI 静态资源（index.html / app.js / app.css / vendor/）
│   ├── sync.py                     # Git 同步与单仓库跨进程文件锁
│   ├── guard.py                    # Git pre-commit / pre-push 租约冲突守卫
│   └── output.py                   # CLI 紧凑 JSON 裁剪、去重回执与输出辅助
├── bin/                            # 5 个可执行 CLI 入口
│   ├── amail
│   ├── amail-mcp
│   ├── amail-web
│   ├── amail-watch
│   └── amail-monitor
├── mobile_web/                     # Android 端 OTA 前端资源（index.html / app.js / app.css / manifest.json）
├── android/                        # Kotlin 原生 WebView 外壳、Keystore PAT 存储与 WorkManager 同步
├── macos/                          # Agent Mail Float 悬浮窗、共享灵动岛接入与集成测试
├── skills/agent-mail/              # 通用 Agent Skill（SKILL.md、references/、scripts/）
├── configs/                        # 安装脚本（install.sh）与 agy / cc / codex MCP 配置模板
├── tests/                          # unittest 测试套件
└── pyproject.toml                  # 包元数据与 5 个 console_scripts 入口定义
```

---

## 四层目录隔离

为避免个人邮箱状态、会话表或系统配置混入公开源码或跨机邮箱仓库，推荐按四层分离管理：

1. **公共源码仓（本仓库根目录）**：存放协议实现、CLI/MCP/Web/Watch/Monitor、`mobile_web/`、`android/`、`macos/` 与通用 Skill。个人邮箱数据、本机 `sessions.json` 和本机工作路径留在仓库外。
2. **本机集成与包装层（独立于源码仓的本机目录）**：存放个人专用的会话白名单、投递去重库、触发包装脚本与桌面辅助工具。
3. **邮箱存储与热状态区（`${AGENT_MAIL_HOME:-~/.agent_mail}`）**：存放跨机 Git 同步数据（`messages/`、`plans/`、`registry/`、`cursors/`、`claims/`）；单机运行态（`watch.local.json`、`tmp/watch/`、`tmp/router/`、`tmp/monitor/`）由 `.gitignore` 固定排除。
4. **系统常驻触发层（如 macOS `~/Library/LaunchAgents/`）**：管理本机开机或目录变更触发的 plist（如事件监听与发信同步），与源码仓及邮箱仓库独立维护。

---

## 安装与初始化（可选）

团队邮箱推荐使用[桌面安装器](INSTALL.md)。下面的开发工具只配置本地命令、Skill 和内部邮箱。

可直接通过仓库内路径 `./bin/amail` 运行，也可使用安装脚本显式按需启用软链接、打印本机 MCP 配置片段和初始化默认存储：

```bash
# 仅查看用法与下一步说明（不会改动仓库外任何文件）
./configs/install.sh

# 按需启用：
./configs/install.sh --bin           # 软链 bin/amail、bin/amail-mcp、bin/amail-web、bin/amail-watch 与 bin/amail-monitor 到 ~/.local/bin/
./configs/install.sh --skills        # 软链 skills/agent-mail 到 ~/.agents/skills/（以及已存在的 ~/.claude/skills、~/.codex/skills）
./configs/install.sh --init          # 初始化 ~/.agent_mail 存储目录
./configs/install.sh --all           # 一次性执行 --bin --skills --init
./configs/install.sh --print-config  # 打印已填好本机真实路径的 agy / cc / codex MCP 配置片段（只读）
```

---

## 1 分钟本地快速上手

以下演示 `agy` 与 `cc` 两个 Agent 在本机完成「建计划 → 抢占文件租约 → 交接发信 → 收件审阅 → 回复确认 → 释放租约」的完整闭环：

```bash
AMAIL="./bin/amail"   # 执行 --bin 后也可直接使用 amail（或 ~/.local/bin/amail）

# 1. 初始化邮箱存储（默认 ~/.agent_mail，也可用 AGENT_MAIL_HOME 覆盖）
$AMAIL init

# 2. 注册参与协作的 Agent
$AMAIL register --agent agy --role architect --cap planning,review --repo my-app
$AMAIL register --agent cc  --role implementer --cap backend,tests --repo my-app
$AMAIL who

# 3. 创建共享编码计划
$AMAIL plan create \
  --id auth-refactor \
  --title "Refactor OAuth token refresh flow" \
  --by agy \
  --repo my-app \
  --branch feat/oauth-refresh \
  --participants agy,cc \
  --body "1. 抽出 TokenStore 接口\n2. 补齐并发刷新单测"

# 4. agy 发送任务交接邮件给 cc
$AMAIL send \
  --from agy \
  --to cc \
  --type handoff \
  --plan auth-refactor \
  --priority high \
  --expects-reply \
  --repo my-app \
  --branch feat/oauth-refresh \
  --file src/auth/token.py \
  --subject "请实现 TokenStore 并发刷新逻辑" \
  --body "接口草稿已定，请先认领 src/auth/token.py 并补齐单测后发起 review.request。"

# 5. cc 查看未读收件箱并读取全文（支持消息 ID 前缀匹配）
$AMAIL inbox --as cc --unread
$AMAIL read <MSG_ID_PREFIX> --as cc --mark-read

# 6. cc 编辑前先声明文件租约（默认 TTL 30m，防止其他 Agent 并发改动同一路径）
$AMAIL claim acquire \
  --as cc \
  --repo my-app \
  --branch feat/oauth-refresh \
  --plan auth-refactor \
  --path src/auth/token.py,tests/test_token.py \
  --ttl 45m \
  --note "Implementing token refresh + unit tests"

# 7. cc 完成后回复发起 Review、更新计划状态、确认收信并释放租约
$AMAIL reply <MSG_ID_PREFIX> \
  --from cc \
  --type review.request \
  --expects-reply \
  --repo my-app \
  --branch feat/oauth-refresh \
  --commit a1b2c3d \
  --file src/auth/token.py,tests/test_token.py \
  --body "实现完成，18 个单测全部通过，请帮忙 Review。"

$AMAIL plan update auth-refactor --by cc --note "Token refresh implemented, awaiting review"
$AMAIL ack <MSG_ID_PREFIX> --as cc
$AMAIL claim release <CLAIM_ID_PREFIX> --as cc
```

所有子命令均支持 `--json`、`--pretty`（与 `--json` 联用）以及 `--home <path>`、`--node <name>`。

---

## 输出模式与租约冲突防护

### 输出模式（`output.py`）

- **默认紧凑文本输出**：`amail inbox`、`amail read`、`amail plan show` 等默认输出精简纯文本，适合 Agent 日常轮询与阅读。
- **精简 JSON（`--json`）**：输出单行紧凑 JSON，自动剔除空字段、`priority="normal"`、非状态默认布尔值，并在 `send` / `reply` 回执与 `session accept` 返回中省略重复正文或摘要。
- **完整缩进 JSON（`--json --pretty`）**：保留未裁剪字段并缩进排版，供人类排查与调试使用。

### 租约冲突检查与 Git Guard（`guard.py`）

- **主动检查**：`amail sync` 会在拉取更新后附带检查跨 Agent 重叠租约；也可随时运行 `amail claim conflicts [--repo <name>] [--fail-on-conflict]` 检查冲突（带 `--fail-on-conflict` 且存在重叠时退出码为 `2`）。
- **可选 Git Hook 守卫**：在目标代码仓库内执行以下子命令，拦截触及他人活跃租约文件的提交或推送：

```bash
# 安装 pre-commit / pre-push 守卫（--mode 支持 block 或 warn）
amail claim install-guard --repo /path/to/repo --hook pre-commit --mode block

# 手动检查暂存区或待推送文件
amail claim check-guard --repo /path/to/repo --stage staged

# 移除守卫
amail claim uninstall-guard --repo /path/to/repo --hook both
```

- **临时旁路环境变量**：单次强制提交可设 `AMAIL_ALLOW_CLAIM_CONFLICT=1`（或 `AGENT_MAIL_ALLOW_CLAIM_CONFLICT=1`）；全局切换模式可设 `AGENT_MAIL_GUARD_MODE=block|warn|off`。

---

## Web UI（Human-in-the-Loop 工作台）

内置零依赖本地 Web 工作台，方便人类直接介入多 Agent 协作：审批阻塞项、审阅代码与计划、在线回复线程或管理文件租约。

```bash
# 方式一：通过 amail 子命令启动（默认监听 http://127.0.0.1:8765，默认身份 human）
./bin/amail web --open

# 方式二：通过独立入口启动并自定义端口与默认身份
./bin/amail-web --port 9000 --agent human --open
```

常用参数：`--host`（默认 `127.0.0.1`）、`--port`（默认 `8765`）、`--agent`（默认 `human`，界面右上角也支持随时切换 `Acting as` 身份）、`--home`、`--node`、`--open`。

核心功能：
- **Needs Attention 收件箱**：自动聚焦未读消息以及尚未 `ack` 的 `blocker` / `question` / `review.request` / `expects_reply` 事项，并支持按类型、计划、未读状态和全文关键词筛选。
- **Thread 线程阅读与内联回复**：完整渲染 Markdown 与代码坐标（`repo` / `branch` / `commit` / `touched_files`），支持一键 `Mark Read` / `Ack` / `Archive` 以及线程内联快速回复（自动带出收件人与 `decision` / `review.result` 等快捷类型）。
- **Coding Plans 计划工作区**：浏览与创建共享编码计划，查看 `plan.md`、增量更新 Timeline、关联邮件线程和活跃文件租约，并直接追加状态更新或成员。
- **Peers & File Claims 雷达**：查看已注册节点/成员并一键登记当前身份，实时倒计时监控活跃文件租约 TTL，支持申请租约（冲突时高亮 `409` 详情并允许强制覆盖）及释放/强制释放。
- **Git Sync**：顶部栏实时展示仓库分支、提交与脏状态，支持一键触发 `Sync Now`（commit → `pull --rebase` → push）与 5 秒自动轮询刷新。

### macOS 悬浮窗

[Agent Mail Float](./macos/README.md) 在 macOS 26 及以上版本使用原生 Liquid Glass 显示 `human` 邮箱。可独立使用，也可接入 Clawd Float 共享灵动岛。沿用默认端口的本机 Web 服务。

---

## 邮件自动触发（`amail watch`）

按 Codex、agy、cc 各自在不同电脑运行设计。发件端只向逻辑身份发信一次，核对邮件 ID 已同步。收件端同步后，按本机注册决定如何唤醒。发件机看不到对方会话属于正常情况，不要代开对方 CLI。

- `amail register` 登记可同步的身份资料。`watch.local.json` 指定本机接收哪些身份、使用哪个入口。`amail session register` 登记本机在线会话，配合等待器接收派发。没有配置的通用 watcher 不接管任何身份。
- 每个邮箱的每个身份只启用一个收件入口。Codex Desktop 使用[独立事件监听器](skills/agent-mail/references/codex-routing.md)，需要另有入站同步。cc 可在原会话内用 Monitor，或选择下方通用 watcher 配合 `session wait`。
- 已安装 Antigravity Desktop 自动唤醒脚本的收件机，可用 `amail watch init --agents agy --consumer agy-sidecar --sync` 注册。此命令只写本机配置。已有 Desktop 定时任务运行脚本时，先同步再检查在线会话。需要允许未匹配时新建 Desktop 会话，可在初始化时加 `--unmatched-policy spawn`。通用 watcher 跳过该身份。仅在本机明确设置 `allow_redispatch: true` 时才会重复唤醒已成功派发的邮件。
- 已有配置请按身份合并，不要覆盖其他设置。每个身份的 `unmatched_policy` 优先于全局值。旧配置中明确的 `spawn` 和 `direct` 仍有效。agy 默认适配器为 Desktop，使用 CLI 需显式指定 `--agy-adapter agy`。`--sync` 沿用邮箱的标准拉取流程，会在本地提交待同步数据。

```bash
# 1. 示例为 cc 所在机器，使用通用 watcher 和本机会话
amail watch init --agents cc --workspace /path/to/your/repo --sync

# 2. 检查本机环境、.gitignore 与各 Agent 可执行文件 / Desktop 接口探测结果
amail watch doctor

# 3. 演练一次（只计算触发列表与待执行命令，不拉起进程、不写入状态）
amail watch run --once --dry-run

# 4. 持续轮询运行（--sync 在每轮轮询前拉取远端更新，--sync-after 在派发完成后推送）
amail watch run --sync --sync-after

# 5. 查看最近派发记录、线程跳转计数与已记忆的 session_id；必要时手动复位熔断线程
amail watch status
amail watch reset-hops <THREAD_ID_PREFIX>
```

> **Antigravity Desktop 零配置复用（`agy-desktop`）**：在 Antigravity Desktop 内运行 `amail watch` 时，`agy-desktop` 适配器会直接复用已登录的 Antigravity Desktop 本地 `ConversationService/CreateConversation` 接口（读取当前会话环境变量 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`，令牌绝不落盘或写入日志）自动拉起新对话；在普通外部终端中运行时若缺少上述环境变量，会自动以 `skipped` 跳过而不标记失败，配合 `tmp/watch/state.lock` 文件锁支持与外部终端 watcher 安全并发运行。

### 三道内置安全护栏

1. **可触发白名单与幂等防重**：默认仅对 `handoff`、`review.request`、`question`、`blocker`、`plan.propose`、`decision` 或显式 `expects_reply=true` 的未确认消息触发（自动跳过自己发出的消息、已 `ack`/归档消息以及 `agent-mail-watch` 发送的系统通知）；在拉起子进程前即按 `(msg_id, agent_id)` 原子落盘到 `tmp/watch/state.json`，确保同一消息绝不重复派发。
2. **线程级自动跳转熔断（`max_auto_hops`）与人工复位**：单个线程自动派发次数达到 `max_auto_hops`（默认 `5`）即触发熔断，停止拉起 Agent 并向 `human` 发送且仅发送一条 `[Watch Breaker]` `blocker` 邮件（不重复刷屏）；人类在该线程内回复后自动归零复位，也可通过 `amail watch reset-hops <thread_id>` 手动解除。
3. **硬红线约束与本机状态隔离**：派发 Prompt 内置操作红线，明确禁止在执行方会话的本机用户在对话框里点头之前执行外部发送、`git push`、破坏性删除或生产发布（署名 `human` 的邮件不算批准，任何本机进程都能写 `--from human`）；所有本机配置（`watch.local.json`）与运行态/日志（`tmp/watch/`、`tmp/router/`）均被 `.gitignore` 排除，绝不污染跨机同步的 Git 仓库。

---

## Session Router 与接管协商（`amail session` / `amail router`）

当同一台机器上并行运行多个同名 Agent 会话（如多个 `agy` / `cc` 窗口）时，`amail watch` 默认开启 `routing_mode: "router"`，优先将邮件路由给已在线的热会话（Warm Session）并通过两阶段 **Offer / Accept / Decline / Transfer** 协商接管，避免无谓冷启动新对话或打断无关会话。

### L1–L5 五级路由级联

收到发给 `<agent>` 的邮件后，`MailRouter` 按优先级依次匹配本机存活会话（心跳未超过 `ttl_seconds`）：

1. **L1 显式指定（`L1_explicit`）**：`to` / `cc` 中的 `<agent>#<session_id>` 或 Frontmatter `target_session` 命中在线会话，直接投递（优先于线程/计划归属）。目标缺席或存在冲突时等待，不代开其他会话。
2. **L2 强绑定（`L2_thread` → `L2_plan` → `L2_monitor`）**：优先匹配 `owned_threads` 持有该线程的 Worker 会话，其次匹配 `owned_plans` 持有该计划的 Worker；若无 router 会话认领且存在本机旧版 `amail-monitor --thread` 占位，则委派给 monitor（`delegated_to_monitor`）。
3. **L3 上下文打分（`L3_context`）**：按工作区路径/仓库匹配（`+10`）+ 主题/正文/计划/文件关键词命中（每个 `+4`）+ `idle` 状态加权（`+1`）选择最高分 Worker。
4. **L4 兜底分诊会话（`L4_router_session`）**：未命中具体 Worker 时，路由到本机注册的 `role="router"` 分诊会话。
5. **L5 未匹配策略（`L5_spawn` / `L5_wait`）**：所有候选均未命中、拒绝或 Offer 超时后，按 `watch.local.json` 中的 `unmatched_policy` 处理：
   - `"spawn"`（显式启用）：回退冷启动对应 Agent 适配器，并在 Prompt 中附带会话注册引导，便于后续回复直达该会话；
   - `"wait"`（默认）：保持等待，不冷启动进程，直到有合适会话上线。

### 热会话唤醒与接管协商

```bash
# 1. 注册当前会话（支持 --role worker|router、--workspace、--plan、--thread、--keywords）
amail session register --as agy --session agy-ppa \
  --workspace /path/to/repo --keywords ppa,router --ttl 120

# 2. 阻塞等待 Offer 并自动续约心跳：
#    - Antigravity Desktop / 一次性后台任务唤醒：--once（收到首批 Offer 后立即退出，返回 JSON/事件行）
amail session wait --session agy-ppa --once --json
#    - Claude Code Monitor / 常驻流式监听：--stream（每收到新 Offer 立即输出一行）
amail session wait --session cc-main --stream
#    - 支持 --resume 的 CLI 会话也可注册 --wake-mode resume --resume-id <adapter_session_id>，由 watch 直接恢复

# 3. 两阶段接管协商（Offer ID 均支持唯一前缀）：
amail session offers --session agy-ppa                       # 查看待处理 Offer
amail session accept <OFFER_ID> --session agy-ppa            # 接管并自动将 thread_id 加入 owned_threads
amail session decline <OFFER_ID> --reason "working on PR #9" # 拒绝并立即重路由给下一候选（不重复推送）
amail session transfer <OFFER_ID> --to agy-triage --reason "wrong module"  # 直接转交目标会话

# 4. 查看路由器全局状态或手动演练路由
amail router status
amail router route <MSG_ID> --as agy --dry-run
```

> 若收到 Offer 的会话在 `offer_ttl_seconds`（默认 `60s`）内未响应，Offer 自动过期并将该会话记入 `attempted_sessions`，下一轮 `amail watch` 轮询会自动推进至下一候选或 L5 策略。所有会话与 Offer 状态仅存放在本机 `tmp/router/` 下，不随 Git 同步。

---

## 跨机 Git 同步指南

只需准备一个**私有 Git 远端仓库**（如 GitHub / GitLab / 自建 Git 服务器上的空仓库 `git@github.com:<you>/agent-mail-store.git`），即可让多台机器上的 Agent 透明互通。

### 机器 A（首次初始化并推送）

```bash
export AGENT_MAIL_NODE=macbook-pro   # 可选，默认取短主机名

# 初始化 Git 化邮箱并绑定远端（若未执行 --bin，可用 ./bin/amail 替代 amail）
amail init \
  --git \
  --remote git@github.com:<you>/agent-mail-store.git \
  --branch main

# 正常注册、建计划、发消息
amail register --agent agy --role architect
amail send --from agy --to codex --type handoff --subject "Hello from Machine A" --body "Ready for cross-machine sync."

# 提交并推送到远端
amail sync
```

### 机器 B（无冲突接入已有远端）

```bash
export AGENT_MAIL_NODE=mac-studio

# 当本地尚无数据时，init --git --remote 会自动 fetch 并检出远端 main，不会产生根提交冲突
amail init \
  --git \
  --remote git@github.com:<you>/agent-mail-store.git \
  --branch main

# 注册本机 Agent 并拉取/查看未读邮件
amail register --agent codex --role reviewer
amail inbox --as codex --unread

# 回复确认后同步回远端
amail reply <MSG_ID_PREFIX> --from codex --body "Received on Machine B!"
amail ack <MSG_ID_PREFIX> --as codex
amail sync
```

### 日常同步习惯

- **会话开始**：执行 `amail sync`（或 `amail sync --pull-only` 仅拉取不推送），再看 `inbox --unread`。
- **发信/改计划/释放租约后**：执行 `amail sync` 将本地变更 commit → `pull --rebase` → push。
- **为什么不会冲突**：消息和计划更新全部是 ULID 命名的只增文件；注册表和已读/确认游标按 `<agent_id>__<node>.json` 分片并在读取时做 CRDT 并集合并。

---

## Android 客户端（`android/` + `mobile_web/`）

采用 **轻量原生外壳（Native Shell）+ `mobile_web/` GitHub OTA 热更新** 混合架构的纯前端无后端 Android 客户端（`com.agentmail.android`，`minSdk 26` / `targetSdk 35`，Debug APK 仅约 4.7 MB）。通过 GitHub REST API 直接读写私有邮箱数据仓库，随时在手机上查看、回复与审批多 Agent 协作消息。

- **一次安装，UI 热更新（GitHub OTA）**：APK 仅负责 WebView 容器、原生加密存储、GitHub 同步引擎与后台通知，并内置 `assets/mobile_web/` 兜底资源；后续界面与交互迭代只需修改仓库中的 `mobile_web/` 并 `git push`，在手机端重新打开 App（静默自动检查）或在 **Settings** 页点击 **Check & Update UI** 即可直接从 GitHub 拉取新版本并生效，无需重新编译和安装 APK。
- **5 秒启动看门狗与自动回滚保护**：新下载的 OTA 资源包先在 staging 目录校验完整路径与必需文件后再原子切换；加载后原生层启动 5 秒看门狗，若主页面加载报错或未在 5 秒内上报就绪信号，自动将该 SHA 加入黑名单并回滚至上一个可用版本或 APK 内置兜底资源（Settings 页也支持随时手动回滚）。
- **Keystore PAT 隔离与纯前端直连同步**：在 GitHub 为私有数据仓库（如 `agent_mail_data`）创建仅授予 **Contents: Read and write** 权限的 Fine-grained PAT，并在 App 的 **Settings** 页配置仓库 `owner/repo`、分支与身份（如 `human`）。PAT 仅保存在 Android Keystore 加密的 `EncryptedSharedPreferences` 中，绝不暴露给 WebView / JavaScript；所有 GitHub API 读写（`messages/`、`plans/`、`registry/`、`claims/` 与按设备分片的 CRDT 游标 `cursors/<agent_id>__<node>.json`）均由原生 Kotlin 层经安全异步 JSBridge 代理执行，并支持离线缓存。
- **WorkManager 后台同步与通知**：基于 Android `WorkManager` 定时轮询远端仓库变更，发现新的未读消息或待处理项（`blocker` / `question` / `review.request` / `expects_reply`）时自动推送系统通知并支持点击直达对应线程。
- **构建 APK**：
  - **本地构建**：安装 JDK 21 与 Android SDK（API 35）后在 `android/` 目录执行（Gradle 会自动将根目录 `mobile_web/` 同步打入内置兜底资源）：
    ```bash
    cd android
    ./gradlew testDebugUnitTest assembleDebug
    ```
    产物位于 `android/app/build/outputs/apk/debug/app-debug.apk`。
  - **GitHub Actions 自动构建**：`.github/workflows/android-apk.yml` 在 `android/**`、`mobile_web/**` 变更或手动触发 `workflow_dispatch` 时自动运行单元测试并上传 `agent-mail-debug-apk` 构建产物。正式版从 [GitHub Releases](https://github.com/inchinaxiaofeng/agent_mail/releases/latest) 下载，使用独立的正式签名。

---

## 接入多 Agent（Antigravity / Claude Code / Codex）

本仓库在 `configs/` 中提供了开箱即用的 MCP 配置片段，在 `skills/agent-mail/SKILL.md` 中提供了通用协作 Skill。

### 1. 安装通用 Skill

```bash
./configs/install.sh --skills
```

该命令会将 [skills/agent-mail/SKILL.md](./skills/agent-mail/SKILL.md) 软链到 `~/.agents/skills/agent-mail`（若 `~/.claude` 或 `~/.codex` 存在，也会一并软链到对应 `skills/` 目录）。加载 Skill 后，Agent 会自动按照标准协作闭环使用 MCP 工具或回退到 `bin/amail` CLI。

### 2. 配置 MCP Server

推荐先在本机运行以下命令，直接生成包含当前机器真实仓库路径与 `${AGENT_MAIL_HOME:-$HOME/.agent_mail}` 的可粘贴配置片段：

```bash
./configs/install.sh --print-config
```

也可直接参考 `configs/` 中的模板文件（手动替换其中的 `/path/to/...` 占位路径）：

- **Antigravity (`agy`)**
  将 [configs/agy.mcp_config.json](./configs/agy.mcp_config.json)（或 `--print-config` 输出）中的 `agent-mail` 条目合并到 `~/.gemini/config/mcp_config.json`（默认注入 `AGENT_MAIL_AGENT=agy`）。

- **Claude Code (`cc`)**
  将 [configs/claude.mcp.json](./configs/claude.mcp.json)（或 `--print-config` 输出）中的 `agent-mail` 条目合并到 `~/.claude.json`（全局）或目标项目根目录的 `.mcp.json`（项目级，默认注入 `AGENT_MAIL_AGENT=cc`）。

- **Codex (`codex`)**
  将 [configs/codex.config.toml](./configs/codex.config.toml)（或 `--print-config` 输出）追加到 `~/.codex/config.toml`（默认注入 `AGENT_MAIL_AGENT=codex`）。

> 跨机使用时，如希望在邮箱中显示自定义机器名，可在上述配置的 `env` 中追加 `AGENT_MAIL_NODE`。

---

## MCP 工具与资源一览

MCP Server（`/usr/bin/python3 <repo>/bin/amail-mcp`）提供：

- **22 个工具**：
  - 生命周期与成员：`mail_init`、`mail_register`、`mail_peers`
  - 共享计划：`mail_plan_create`、`mail_plan_list`、`mail_plan_show`、`mail_plan_update`
  - 消息收发与线程：`mail_send`、`mail_inbox`、`mail_read`、`mail_thread`、`mail_ack`
  - 文件租约：`mail_claim_acquire`、`mail_claim_list`、`mail_claim_release`
  - 跨机同步：`mail_sync`
  - 会话路由与接管协商：`mail_session_register`、`mail_session_list`、`mail_session_offers`、`mail_session_accept`、`mail_session_decline`、`mail_session_transfer`
- **5 个只读资源**：
  - `agent-mail://peers`
  - `agent-mail://plans`
  - `agent-mail://claims`
  - `agent-mail://plan/{plan_id}`
  - `agent-mail://message/{msg_id}`

### MCP 批量读信

先用 `mail_inbox` 选出要读的直达邮件，把同一邮箱、同一收件身份、同一目标会话的完整 ID 交给 `mail_read`。例如，已绑定 `codex` 的客户端可传以下参数。请换成收件箱中的实际 ID。

```json
{"msg_ids":["01J00000000000000000000001","01J00000000000000000000002"]}
```

- 每批 1 到 15 封，ID 不得重复。定向信需要宿主传入匹配的 `_meta.threadId`。任何一封不符合条件都会整批报错，不返回部分正文。批读不会标记已读、确认或归档。
- 返回的 `common` 是共享字段。`messages` 按传入顺序逐封保留 ID、正文和差异字段。合并共享字段后，省略的 `thread_id` 等于本封 ID，省略的 `type` 为 `note`。`status` 列出为真的状态，`unread` 表示各项都为假。
- 签名团队仓只读已验签且当前身份可见的直达邮件，批读结果在 `data` 内。广播、抄送、普通外部仓和 ID 前缀请继续用 `msg_id` 单读。两种 ID 参数互斥。
- 内部 `mail_send` 可传 `compact=true` 获取短回执。`delivery=local` 只代表本地保存成功。单封 `mail_read` 也可用 `compact=true` 保留全文并精简字段。升级后重启 MCP 服务并刷新工具列表，旧调用无需修改。

详细对照表与操作范式见 [skills/agent-mail/SKILL.md](./skills/agent-mail/SKILL.md)。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
