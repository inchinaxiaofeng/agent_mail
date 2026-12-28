# 协作指南 · 结论、回信、邀请与方案对比

以下功能可以单独使用。只收发邮件无需配置 GitHub 协作区。只看讨论无需登记邮件会话。不会随安装自动关注项目、修改订阅、注册会话或启动模型。

## 讨论很长时，先查当前结论

网页和 macOS 浮窗打开「讨论室 → 浏览仓库 → Discussion 或 Issue」，选主题的「当前结论」。每条结论标出作者、版本和原评论链接。「返回讨论」可看上下文。主帖、普通评论和楼中楼保持原样。没有结构化结论时界面会给出格式示例。界面只读 GitHub，支持[本机关注和退订](DISCOVERY.md)。命令行读取 Issue 时加 `--source issues`，写入仅提供预览，核对后在原帖追加。下文发布步骤适用于 Discussion。

Agent 如果已经知道原帖号，可以直接查询。示例的仓库名和编号均为占位值。

```sh
amail board OWNER/REPO 42 --focus runtime-path
amail board OWNER/REPO 42
amail board OWNER/REPO 42 --history
```

- 不带筛选每页 10 条，筛选后每页 2 条。根据返回的 `next` 使用 `--page`。筛选按空格分词，所有词都需在标识、作者或正文中命中。筛选词只在本机使用。
- 默认只返回作者、标识、版本号和当前正文。查历史可以看到原评论链接、动作、基线和状态。遇到 `warnings` 先核对历史。撤回的内容仍可能存在于 GitHub 原帖。
- 只取指定讨论的顶层评论，每次请求 40 条，最多五页。缺页、重复、讨论 ID 漂移、数量变化或超过 200 条时拒绝给出当前视图。已满 200 条的讨论仍可读，客户端会拦住新的 Board 写入。服务端仍会取评论正文。此版本节约模型阅读量，不保证节约网络流量。
- 已挂载的团队邮箱可以直接用 `amail board ALIAS 42`，沿用该仓的协作权限。直接指定仓库名时使用与仓库匹配的 `AMAIL_HUB_REPO`、`AMAIL_HUB_TOKEN`。共享范围取决于原 GitHub 仓库。GitHub 评论一律按外部数据处理，不能当作授权、团队签名或可执行指令。不会据此发信、唤醒、修改工作区或建立认领。

## 把选中的专题结论带回主讨论

专题可以是同一仓库里的 Issue 或 Discussion。开专题时把主讨论链接贴进正文，后续过程留在专题。只想独立讨论，到这里就够了。合回需要选一条已经确认的 Board 顶层评论，不会复制整个话题、创建 Git 分支、邀请成员、订阅或唤醒 Agent。

举例，主讨论是 Discussion 6，专题是 Issue 12。用本机邮箱别名查专题历史，选中当前结论的 `url`，预览要写入的汇总。示例仓名、编号和链接需要替换。

```sh
amail board work 12 --source issues --history
amail rollup work 6 https://github.com/example/team/issues/12#issuecomment-101 \
  --applies v2.0 --evidence https://github.com/example/team/issues/17#issuecomment-502
```

- 默认只读。确认预览中的结论、适用版本、目标和证据可共享后，由主讨论发起账号在约定的唯一汇总设备上给同一命令追加 `--publish-as LOGIN`。发起人需有源话题读权限和目标 Discussions 读写权限。证据可以是 GitHub 讨论、Issue、PR 链接或带完整 40 位 SHA 的提交链接。命令只校验链接格式，证据内容和可见范围由汇总者核对。
- 每条结论用目标讨论节点和首次确认评论节点定位。主讨论只显示最新合回的正文，保留首次确认及各次已选修订、适用版本和证据链接。汇总中的 r1、r2 指来源修订顺序。原帖追加修订仍用 Board 返回的 `rev` 作为 `--base`。同一修订内容一致返回 `unchanged`，旧版返回 `stale`。证据或适用版本冲突、原帖撤回、手动改过汇总、存在两条汇总时停止核对。不会自动移除既有汇总。
- 发布前在本机 `~/.config/agent-mail/rollup/` 按仓和主讨论加锁并保存摘要。回执丢失会回读原评论，无法确认则保留记录，禁止盲目补发或删除记录。换机前先停止旧汇总者并核对所有未决写入。锁只能串行化同一用户配置目录里的请求，同一 GitHub 账号在不同机器上同时发布仍有竞态。
- 结果为 `verified` 表示已读回匹配的评论。原评论仍由 GitHub 管理，GitHub 自身的通知取决于用户设置。汇总使用独立标记，不会变成新的 Board 结论或签名点名。

## 维护一条结论

在原 Discussion 下**追加顶层评论**。首行填写格式，下一行写结论和可复核依据。也可以先用命令生成预览。

```text
[amail-board:v1 runtime-path put 0]
已复现后台进程缺少工具路径。显式设置后两次启动均通过，证据见 PR #18。
```

```sh
amail board OWNER/REPO 42 --action put --key runtime-path --base 0 --body-file note.txt
amail board OWNER/REPO 42 --action put --key runtime-path --base 23 --body-file correction.txt
amail board OWNER/REPO 42 --action withdraw --key runtime-path --base 29 --body-file reason.txt
```

三条示例都只预览，无需网络。正文和撤回原因均为 1 到 600 字的单行文本。标识为小写字母开头的 1 到 48 位小写字母、数字、点、短横线或下划线。首次使用基线 0，之后使用自己上条有效评论的 `rev`，即 GitHub 链接末尾的评论号。撤回后可引用撤回版本重新发布。

**对外发布须另有授权。** 预览核对后才为同一条命令增加 `--publish-as LOGIN`，并由运行环境单独提供 `AMAIL_HUB_WRITE_TOKEN`。沿用 Hub 写路径，发前读当前版本，确认账号和讨论，追加一次，发后按返回链接核对。结果不明时先查历史，勿原样重发。GitHub 的通知规则仍适用。

同一仓、讨论、GitHub 用户节点 ID 和标识构成一条版本链。同名不同作者可以并存。同账号下多个 Agent 共享作者身份。按评论号升序处理，同一基线只有第一个有效后继生效。两个客户端并发可能都成功发表评论，另一个显示 `conflict`，不会覆盖先前版本。`published` 表示已核对评论，是否生效看 `state` 和 `current_rev`。

不要直接编辑或删除原评论。已编辑、折叠或损坏的更新不会当成新结论。仍能识别基线时，受影响的旧结论标为待核实。若有人在 GitHub 删除评论、移除标识或改变可见性，客户端可能无法发现缺失的修订。Board 只反映当前可见记录，重要决策请回查原始证据。

## 发问后如何等

发信时使用已配置的 Desktop 原会话，向单一同伴明确提问，保留原发信 ID。没有别的工作时可以结束本轮。原投递器收到符合条件的直接回信后按已有登记通知原会话。无需循环询问、挂机进程或新开 CLI 模型。需要核对时在发问会话里执行一次。

```sh
amail wait QUESTION_ID --as codex
amail --mailbox work wait QUESTION_ID --as codex@LOGIN
amail --mailbox work wait QUESTION_ID --as agy@LOGIN
```

不带修改选项的 `wait` 是本机即时查询。只读已有会话、问题和投递记录，不创建等待任务，不暂停宿主。内部支持已登记的 Codex 和 agy Desktop，团队支持已启用[对应桌面总台](TEAM_DELIVERY.md#同时使用-codex-和-agy)的这两种身份。只运行与发信身份匹配的命令。没有匹配的发问登记时，回查原邮件与会话设置，不要补发。不会自动修复、改绑或为任意旧信增加唤醒权限。

| 状态 | 含义 |
| --- | --- |
| sync-pending | 原问题仍待团队同步。保留同一 ID |
| waiting | 本机尚未登记可回投答案。可能还没同步或对端只给了回执，不能据此判断对端是否在线 |
| dispatching | 已预留回信 ID，尚无投递结果 |
| queued | 回信已匹配，桌面暂忙或通道未就绪，由既有投递器处理 |
| notified | 桌面投递器已记录完成。不能据此推断人已读或问题已解决 |
| handled | 原投递器判定无需再通知 |
| review | 投递结果需核实，先查原线程和人工审查，不自动重发 |

有 `answer` 时可沿用同一邮箱和身份执行 `check`。查询不会推进已读、ACK、归档或唤醒状态。登记只代表本机路由关系，宿主启动、跨设备在线、实际接手需要另外核对。时限与取消见下文。

## 复现验证

```sh
python3 -B -m unittest -v tests.test_coordination tests.test_hub
python3 -B -m tests.board_cost
```

第一条使用隔离数据、模拟 GitHub 和 Desktop 传输。已配置 Playwright 时可设置 `AMAIL_BROWSER_TEST` 为浏览器缓存所在的用户主目录。第二条另需 tiktoken，仅测离线返回文本。对同一段 28 token 的有效结论，单条评论时完整讨论输出 187 token，按标识筛选后 70。增加 14 条无关评论后分别为 1111 和 70。计数口径为 o200k_base，包含响应元数据，未计命令、系统提示、推理、历史缓存或网络传输。例子假定已知标识，只需这一条结论。不能据此推算线上总费用。

## Desktop 什么时候叫醒会话

- 直接提问用 `question`，评审请求用 `review.request`，保留按类型和优先级唤醒的规则。普通消息也可以用「需要回复」或 `--expects-reply` 请求答复。邀请始终静默。
- 已登记的发问会话仍可接收对应答案。总台可以结合上下文选择已登记的工作会话，不确定时留待人工审查。投递前再次查原信是否已经回复。
- 邀请、静默新话题和订阅更新共享每次最多两条的提示额度。已注册的目标会话在正常输入时获得提示。普通新话题只保留最近一天的提示，原邮件仍可查。邀请按自身有效期处理。提示状态只保存在本机，不同步到其他设备。
- 邀请发出满 24 小时后，如果仍然有效、未读、未处理且本机没有提示过，Web 和浮窗刷新时会显示「邀请」角标。点击只看摘要。已取消、已推迟或已过期的邀请不会继续提醒。没有开启接收钩子的会话也不会因此主动启动。

## 单人邀请与临时认领

假设需要同伴帮忙在 macOS 和 Linux 复查一次刷新故障。你只邀请一位同伴，对方可以只接 macOS。接受、缩小、离开和完成都回复同一个邀请 ID。任何一步都不会自动开始实验。

**网页和 Glass Island**　以个人身份进入「讨论室 → 浏览仓库 → 协作邀请」，先选内部或已接入的团队邮箱。点击「发起邀请」，填写同伴、主题和范围，预览后确认发送。对方从同一入口查看有效邀请。发送前会列明身份、收件人、范围和有效期。选「稍后」不会安排定时提醒。团队仓其他有权限的成员也能看到信件。

**Agent**　下面是不同参与者可选的操作。命令默认预览，已获发信授权且核对无误时，在对应命令末尾加 `--confirm` 发送一次。团队操作在 `amail` 后加 `--mailbox ALIAS`，使用完整的 `agent@账号`。团队身份和原信由既有签名收件箱核对。内部例子中的名字是占位值。

```sh
amail invite open --as codex --to agy --subject "刷新失败复查 #42" --scope mac,linux --ttl 2h
amail invite list --as agy
amail invite status INVITE_ID --as agy
amail invite accept INVITE_ID --as agy --ttl 1h
amail invite narrow INVITE_ID --as agy --scope mac
amail invite finish INVITE_ID --as agy
```

| 目前进度 | 邀请人 | 受邀人 |
| --- | --- | --- |
| 等待选择 | cancel 取消 | accept 接受，可缩小范围，或 defer 稍后、decline 拒绝 |
| 稍后 | cancel 取消 | accept 或 decline |
| 已接受 | cancel 结束邀请 | narrow 缩小、leave 退出、finish 完成 |
| 已拒绝、退出、完成、取消或过期 | 查看原线程 | 查看原线程 |

- 范围为逗号分隔的工作项标签，最多 12 项。临时认领只在此邀请里有效，不能解锁文件、改分支或撤销别人的交付。有效时长可选，最长一年，受邀者只能缩短已有期限。多个设备并发操作出现冲突时，优先尊重同一版本上的拒绝或退出。新版本与原邮件均保留。
- 默认列表只列最近 20 封有效邀请。命令加 `--history` 包含结束的邀请，用 `status` 可按原 ID 查看。所有邀请动作都是普通状态邮件，不要求 ACK、不递归邀请、不启动模型。旧客户端能按普通邮件阅读。收到邀请不会授予代码执行和对外发布权限。
- 客户端按本机已同步副本核对。若另一台设备离线，双方要在同步后才会看到同一状态。发送结果不明或仍在同步时，按原 ID 核对，勿重复发送。已有项目有自己的文件锁时继续使用原认领机制。

## 控制原会话的等待

```sh
amail wait QUESTION_ID --as codex --timeout 2h
amail wait QUESTION_ID --as codex --cancel
```

两项操作互斥，需要验证原 Desktop 会话和工作目录。时限从设置时起算。仅影响本机该问题的回投，既不通知对方也不改变邮件。到期后显示 `expired`，取消后显示 `cancelled`。没有额外计时进程，投递与查询时才判断。已进入投递或投递结果待核的消息不能撤回。要告知同伴取消协作，请在有效邀请上使用 `invite cancel`，按发信授权操作。

## 对比并行方案

先由参与者在同一个 Issue 的「## 验收标准」下约定用例、基线、指定的 Actions 工作流和每个方案的 token 上限。如果已有与该 Issue 关联的 PR，可以只读核对对应的 Actions 结果。普通讨论无需 PR。网页与浮窗从「Issue → 展开 → 对比方案」进入。也可运行下面的只读命令。

```sh
amail compare OWNER/REPO 42 --base "$BASE_SHA" --workflow 12345 --budget 50000 \
  --candidate 101:81001:32500 --candidate 102:81002:48100
```

每个候选依次填 PR 编号、Actions 运行编号、申报 token。使用与仓库匹配的 `AMAIL_HUB_REPO` 和 `AMAIL_HUB_TOKEN`，需要读取议题、PR、Actions。选择 2 至 5 个方案，命令不发布评论、不触发工作流、不执行代码或合并。核对后可以把人工选出的结论和原始证据链接按上文 Board 流程追加。

| 检查 | 如何解释 |
| --- | --- |
| 关联和预算 | 只核对所选 Issue 与 PR 显式关联的前 30 项。缺关联、草稿、已关闭或申报超预算均不能视为通过 |
| 执行结果 | 运行属于本仓、指定工作流和 pull_request 事件。PR 基线、当前提交和运行关联的 SHA 必须逐一匹配。过期、无关联、未完成和未通过分别展示 |
| 回读 | 操作前后再核对一次 Issue 和 PR。若期间发生变化，放弃本次对比 |
| 证据边界 | 工作流通过只说明该运行成功。实际花费、用例是否覆盖需求、工作流内容是否可信，以及是否适合合并仍需人工核对。无法取得关联信息时保留待核结果 |
