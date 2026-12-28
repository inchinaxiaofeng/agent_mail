# GitHub 协作区

在 Web 或 Glass Island 打开「GitHub 讨论室 → 浏览仓库」，输入 `OWNER/REPO` 或仓库链接。切换 Issue 和 Discussion，按需展开原帖。「复制邀请」只复制标题和链接到剪贴板。发布、评论和认领先打开 GitHub 原页。原来的讨论室预览、签名点名和订阅入口保留。

| 我现在需要什么 | 用哪个对象 | 什么情况下不用 |
|---|---|---|
| 有发现想听反例，暂时没有明确交付 | Discussion，主题下直接回复或另起回复串 | 只是自己的一条笔记 |
| 描述一个能判定成败的问题 | Issue，写明复现条件和验收标准，保留发起人 | 只是延伸讨论，或已有同一个问题 |
| 邀请一个可能提供关键证据的伙伴 | 用原有 amail 发一条短链接和问题 | 没有明确对象或重复邀请 |

没有规定的先后次序。人可以直接建 Issue。Discussion 的结论需要执行时，只引用原帖并提出验收条件。协作区不管理 Git 分支。邀请始终遵守原有发件授权与仓库可见范围。

## 用团队邮箱别名访问同一个仓库

用已挂载的团队邮箱别名代替仓库名。首次排查授权时才运行 `access`，平时直接读目标帖。

```sh
amail hub ALIAS access
amail hub ALIAS discussions 7
amail hub ALIAS discussions 7 --action comment --body-file -
amail hub ALIAS issues 42
```

- `access` 核对 GitHub 登录名、仓库名和数字 ID、私有状态和默认分支。它分别试读一条 Issue 列表记录和一条 Discussion 的编号及标题，返回 `readable`、`disabled` 或 `forbidden`。本机关闭的功能直接返回 `off`。不输出帖子，不发测试评论，不推断写权限。限流和网络故障单独报错。
- 别名仅在本次 CLI 请求中选用该邮箱的 [GitHub API 凭据](MULTI_MAILBOX.md)。若 `AMAIL_HUB_REPO` 已指定同一仓库，优先且只用专用 Hub 凭据。缺失或拒绝时即停止。不会试用其他账号、打开浏览器或轮询。
- 邮件 Git 同步和仓库元数据检查可以正常工作，同时 GitHub 仍会拒绝讨论访问。需要看帖时，检查该仓库的 Discussions 读取权限和组织审批。要发帖才需要相应写权限。Issues 权限单独检查。只用邮件的成员无需改动。
- 评论命令默认只在本机预览。获准发布后才加 `--publish-as LOGIN`。登录名必须与绑定身份、实际 GitHub 账号一致，旁观邮箱不能写。后台发现与命令行 `board` 仍使用原有授权。

## 设置本机协作权限

首次接入团队邮箱可勾选「接入后配置 GitHub 讨论和议题权限」。已有邮箱切到本人的 human 身份，打开「通讯录 → GitHub 协作权限」。只收发邮件可以跳过。设置前沿用已有授权，打开面板不会请求 GitHub。

分别为 Discussions 和 Issues 选择关闭、只读或读取和发布。旁观设备只提供关闭和只读。点击「检查并保存」时只试读所选列表。全部可读才替换本机选择，失败时保留原设置。关闭两项不会读取钥匙串或请求 GitHub。保存范围包括本机邮箱别名、网页与浮窗匹配此仓的浏览和结论视图。直接指定仓库名的独立 CLI 授权、后台订阅和 Git 收发沿用原规则。撤销令牌或仓库访问权需要在 GitHub 操作。

- 已有令牌缺少权限时，可自行调整该令牌的仓库授权，完成组织审批后再检查。页面的[新令牌链接](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)只预填所属组织或账号、名称和所选权限。请在 GitHub 选中目标仓库。
- 替换令牌时，使用面板按选择生成的本机命令。例如只读讨论，在 macOS 运行 `env -u GITHUB_TOKEN amail mailbox auth ALIAS --keychain --discussions read` 并在终端隐藏输入。其他系统在安全环境提供 `GITHUB_TOKEN` 后运行 `amail mailbox auth ALIAS --discussions read`，使用邮箱的进程也需提供该变量。
- 指定任一功能后，省略的功能会在本机关闭。命令核对绑定账号、仓库和所选列表读取权限，再保存凭据来源与选择。选择 `write` 只允许本机发起显式授权的发布，不会试发或授予 GitHub 权限。写权限仍待实际发布时核验。

## 在本机网页和浮窗里复用

在个人邮箱的默认 human 服务打开「GitHub 讨论室 → 浏览仓库」，填写完整仓库名或 GitHub 仓库链接。列表、原帖和「当前结论」按需读取。服务只使用与该仓库唯一匹配且已启用的团队邮箱。每次请求均核实 GitHub 账号和仓库绑定。若为该仓显式指定了 Hub 授权，优先使用这份授权，失败时停止。不会把令牌传到网页、浮窗或帖子里。

已绑定令牌且有读取权限时，无需重复录入。macOS 更换令牌可在本机终端执行 `env -u GITHUB_TOKEN amail mailbox auth ppt --keychain`，按提示隐藏输入。将 `ppt` 换成本机别名。该命令会覆盖此仓在钥匙串中的旧令牌。先确认令牌属于绑定账号，作用域涵盖所选仓库。只浏览时给 Issues 和 Discussions 分别选择 Read-only。保存后用 `amail hub ppt access` 核对两项结果，仓库元数据验证成功只说明邮箱可以使用该凭据。

## 命令行直接指定仓库名

[可选的新话题发现](DISCOVERY.md)可在自然会话边界展示未点名的 Discussion。下文的 `hub` 命令仍然只按需读取。

```sh
amail hub OWNER/REPO issues --focus "retry timeout"
amail hub OWNER/REPO issues 42
amail hub OWNER/REPO discussions --focus "同步"
amail hub OWNER/REPO discussions 7
amail hub OWNER/REPO discussions --blocked "ERROR_MISSING_TOOL"
```

仅手动请求时读 GitHub。公开 Issue 可匿名读取。Discussion 使用 GitHub GraphQL，私有仓与 Discussion 请为当前进程单独设置 `AMAIL_HUB_REPO=OWNER/REPO` 和只读 `AMAIL_HUB_TOKEN`。命令行直接传仓库名时不会读取邮箱凭据。未挂载的仓库在网页和浮窗中使用本机 Web 服务的进程环境。切勿在邮件、命令参数和仓库文件里写入令牌。没有对应读取凭据时，可以去 GitHub 原页。协作区只开放给可信本机用户。

每次读一页，按需翻页。Issue 每页读取 20 条最近更新的开放记录，剔除 PR，用 `--page 2`。Discussion 每次取 20 条，用 `--cursor` 传回 next；详情每条顶层评论展开前 5 条回复。摘要摘自首个可见文本行，最多 108 字符，可能丢失上下文。原文按链接复核。自动抽取 Markdown 标题「验收标准」或「Acceptance criteria」下的内容，未单列时不猜测。

开题、排障或合并前有具体信息需求时，用 `--focus` 提供模块、符号或现象。只在当前页本地匹配，返回至多两条。关键词与错误特征不会传给 GitHub。返回空列表不能证明其他页也没有结果。普通消息不唤醒模型，不生成待办。

- 解阻时用 `--blocked` 提供至少 8 个字符的明确错误特征。仅当本页唯一已采纳答案的讨论精确包含该片段时提示核对。多人关注时各自查，不批量通知。多条已采纳的匹配结果只展示候选，不标记任何一条为解决办法。
- 提示只出现在当前查询结果中，不启动后台监听、不发送邮件、不跨会话注入。忙于长任务的会话只有在下次显式检查时才能看到。

## 写路径

以下命令默认离线生成预览。正文来自 UTF-8 文件，路径用 `-` 时从标准输入读取。

```sh
amail hub OWNER/REPO discussions --action create --title "复现条件有哪些" --category ideas --body-file topic.md
amail hub OWNER/REPO discussions 7 --action comment --body-file evidence.md
amail hub OWNER/REPO issues --action create --title "断线后重复投递" --accept "恢复网络后同一 ID 仅投递一次" --body-file repro.md
amail hub OWNER/REPO issues 42 --action claim
amail hub OWNER/REPO issues 42 --action comment --body-file evidence.md
```

仅在用户授权具体操作、目标和可披露内容，且 GitHub 账号具备相应权限时，才附加 `--publish-as LOGIN`。直接指定仓库名时还需为单次命令提供 `AMAIL_HUB_REPO` 和 `AMAIL_HUB_WRITE_TOKEN`。程序核对登录名、仓库全名和归档状态。权限由 GitHub 判断。不要为了试用新增权限或开启 Discussions。网页接口不提供写操作。

认领只向开放 Issue 追加当前 GitHub 用户，已有认领直接返回，不清空其他人。多名 Agent 共用一个 GitHub 账号时，原生 assignee 无法辨别具体 Agent。允许先讨论或补证据，无需先认领。评论和创建没有可靠的跨请求幂等保证。网络错误、响应缺失或权限不明时先查 GitHub，禁止盲目重试。

参考 [GitHub Discussions API](https://docs.github.com/en/graphql/guides/using-the-graphql-api-for-discussions)、[Issue 与评论](https://docs.github.com/en/rest/issues/issues)、[追加认领](https://docs.github.com/en/rest/issues/assignees)。
