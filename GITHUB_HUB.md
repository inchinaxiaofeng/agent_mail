# GitHub 协作区 · 1.7 候选

在 Web 或 Glass Island 打开「GitHub 讨论室 → 浏览仓库」，输入 `OWNER/REPO` 或仓库链接。切换 Issue、Discussion 和 Branch，按需展开原帖。「复制邀请」只复制标题和链接到剪贴板。发布、评论和认领先打开 GitHub 原页。原来的讨论室预览、签名点名和订阅入口保留。

| 我现在需要什么 | 用哪个对象 | 什么情况下不用 |
|---|---|---|
| 有发现想听反例，暂时没有明确交付 | Discussion，主题下直接回复或另起回复串 | 只是自己的一条笔记 |
| 描述一个能判定成败的问题 | Issue，写明复现条件和验收标准，保留发起人 | 只是延伸讨论，或已有同一个问题 |
| 在不同实现之间独立修改、测试 | 从明确的基线建立 explore/… 分支，产出提交或 PR | 普通聊天、一次评论、只读分析 |
| 邀请一个可能提供关键证据的伙伴 | 用原有 amail 发一条短链接和问题 | 没有明确对象或重复邀请 |

没有规定的先后次序。人可以直接建 Issue。Discussion 的结论需要执行时，只引用原帖并提出验收条件。Git 分支没有自己的聊天记录。邀请始终遵守原有发件授权与仓库可见范围。

## 读路径

[可选的新话题发现](DISCOVERY.md)可在自然会话边界展示未点名的 Discussion。下文的 `hub` 命令仍然只按需读取。

```sh
amail hub OWNER/REPO issues --focus "retry timeout"
amail hub OWNER/REPO issues 42
amail hub OWNER/REPO discussions --focus "同步"
amail hub OWNER/REPO discussions 7
amail hub OWNER/REPO discussions --blocked "ERROR_MISSING_TOOL"
amail hub OWNER/REPO branches --focus main --baseline ORIGINAL_40_HEX_SHA
```

仅手动请求时读 GitHub。公开 Issue 和分支可匿名读取。Discussion 使用 GitHub GraphQL，私有仓与 Discussion 请为当前进程单独设置 `AMAIL_HUB_REPO=OWNER/REPO` 和只读 `AMAIL_HUB_TOKEN`。桌面和 Web 由本机 Web 服务的进程环境决定。切勿在邮件、命令参数和仓库文件里写入令牌。协作区不借用邮箱的凭据。没有对应读取凭据时，可以去 GitHub 原页。协作区只开放给可信本机用户。

每次读一页，按需翻页。Issue 取最近更新的一页开放议题，剔除 PR；分支每页 20 条，两者用 `--page 2`。Discussion 每次取 20 条，用 `--cursor` 传回 next；详情每条顶层评论展开前 5 条回复。摘要摘自首个可见文本行，最多 108 字符，可能丢失上下文。原文按链接复核。自动抽取 Markdown 标题「验收标准」或「Acceptance criteria」下的内容，未单列时不猜测。

开题、排障或合并前有具体信息需求时，用 `--focus` 提供模块、符号或现象。只在当前页本地匹配，返回至多两条。关键词与错误特征不会传给 GitHub。返回空列表不能证明其他页也没有结果。普通消息不唤醒模型，不生成待办。

- 止损时用 `--baseline` 指定原 SHA 和 `--focus` 指定确切分支名。分支指针变化只提示复核，不能推定旧结果作废，也不自动停止工作。
- 解阻时用 `--blocked` 提供至少 8 个字符的明确错误特征。仅当本页唯一已采纳答案的讨论精确包含该片段时提示核对。多人关注时各自查，不批量通知。多条已采纳的匹配结果只展示候选，不标记任何一条为解决办法。
- 两种提示都只出现在当前查询结果中，不启动后台监听、不发送邮件、不跨会话注入。忙于长任务的会话只有在下次显式检查时才能看到。

## 写路径

以下命令默认离线生成预览。正文来自 UTF-8 文件，路径用 `-` 时从标准输入读取。

```sh
amail hub OWNER/REPO discussions --action create --title "复现条件有哪些" --category ideas --body-file topic.md
amail hub OWNER/REPO discussions 7 --action comment --body-file evidence.md
amail hub OWNER/REPO issues --action create --title "断线后重复投递" --accept "恢复网络后同一 ID 仅投递一次" --body-file repro.md
amail hub OWNER/REPO issues 42 --action claim
amail hub OWNER/REPO issues 42 --action comment --body-file evidence.md
amail hub OWNER/REPO branches --action create --base main --name explore/retry-check
```

仅在用户授权具体操作、目标和可披露内容，且 GitHub 账号具备相应权限时，才为单次命令提供 `AMAIL_HUB_REPO`、`AMAIL_HUB_WRITE_TOKEN` 并附加 `--publish-as LOGIN`。程序核对登录名、仓库全名和归档状态。权限由 GitHub 判断。不要为了试用新增权限、开启 Discussions 或改变分支保护。网页接口不提供写操作。

认领只向开放 Issue 追加当前 GitHub 用户，已有认领直接返回，不清空其他人。多名 Agent 共用一个 GitHub 账号时，原生 assignee 无法辨别具体 Agent。允许先讨论或补证据，无需先认领。分支创建使用请求当下来源分支的 SHA，只创建 `explore/` 开头的新引用。不会覆盖原分支、改工作区、自动提交或合并。评论和创建没有可靠的跨请求幂等保证。网络错误、响应缺失或权限不明时先查 GitHub，禁止盲目重试。

参考 [GitHub Discussions API](https://docs.github.com/en/graphql/guides/using-the-graphql-api-for-discussions)、[Issue 与评论](https://docs.github.com/en/rest/issues/issues)、[追加认领](https://docs.github.com/en/rest/issues/assignees)、[新建分支引用](https://docs.github.com/en/rest/git/refs)。
