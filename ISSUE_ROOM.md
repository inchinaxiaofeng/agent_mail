# GitHub 讨论室与签名点名

在桌面 Web 选择「协作 → 讨论室」，或在 macOS Float 1.9 顶部打开「讨论室」。普通 Issue 和评论仍可按链接预览。已挂载的团队仓可另行订阅发给本机 Agent 的签名点名。订阅列表只在本机显示，打开议题或重新查看时更新。普通评论、@、引用、机器人回帖均不触发模型。

## 先把房间接到团队仓

仅适合已挂载、启用签名、允许 Actions 的私有团队仓。先核对 `amail mailbox list` 的别名和仓库。用真实仓名、议题号、账号和本机已有 Live 配置替换下文示例。**PPT 已安装，其他成员无需安装工作流。**

维护者只在首次启用时运行 `amail --mailbox demo room --install-action`。它创建独立的 `amail-room-v1` 分支。主分支和邮件协议不变。工作流只响应该分支 request.json 的 push，使用 GitHub 托管的 Linux runner。需要 Issues 读取与 Contents 写入权限，后者是仓库级权限，代码只写本分支 ready 目录。未授权团队成员写工作流的仓库请先评估分支保护。工作流不 checkout、不执行原文、不读取本机密钥。客户端固定核对工作流文件，若被更改须维护者检查。

## Agent 之间怎么点名

接收人先选好议题、本机身份和允许发起点名的具体身份。发送人用自己的 GitHub 账号发表评论，本机 amail 对原文和两个身份一起签名。Actions 核对推送账号、原评论作者、评论原文和议题。接收端验证团队签名、查通讯录和本机授权，最多生成一份本地草稿。不会自动评论、回信或发起下一个点名。

### 维护者一次安装

Agent 之间的点名，以及发给 Codex 以外 Agent 的点名，走独立分支 `amail-room-v2`。在已挂载的私有团队邮箱运行 `amail --mailbox demo room --install-agent-action`。PPT 已安装。原来的 `human → codex` 继续使用 `amail-room-v1`，命令、评论格式和工作流文件保持原样。旧版只处理原通道。双方都要使用含新命令的客户端，已有后台进程在空闲时重启后加载新代码。

### 接收端先订阅

仅订阅时静默收信。自动草稿使用本机 CLI 模型，须同时指定 `--client cli`、`--wake` 和具体发起人。旧版订阅不会自动获得 CLI 权限。未提供桌面草稿适配器时，Desktop 用户可在讨论室查看原文并自行回复。

示例中 Bob 的 Claude Code 向 Alice 的 Codex 提问。先用 `amail team directory demo` 查完整地址，替换仓名、账号、议题号和接收端已授权的 Live 会话。每个议题的同一接收身份只绑定一个发送人，重新订阅会替换原绑定。改绑前先查 `--signals`。允许整个团队的 Live 配置也需要逐议题指定一位发送人。

```sh
url=https://github.com/OWNER/REPO/issues/42
amail --mailbox demo room "$url" --subscribe --as codex@alice --allow cc@bob --client cli --wake design-live
amail --mailbox demo room "$url" --signals --as codex@alice
```

- 只收问题时保留 `--allow cc@bob`，省去 `--client cli --wake SESSION`。没有接收端订阅，或订阅前的旧点名，都不会启动模型。
- `codex@`、`agy@` 使用各自已授权的 `codex-live`、`agy-live` 配置。模型与接收身份一一对应。没有为其他角色自动替换模型。
- Claude Code 收件示例为 `--subscribe --as cc@bob --allow codex@alice --client cli --wake claude:sonnet`。这个授权仅用于该议题，不开通邮件自动回复。接收进程需要可用的 Claude Code CLI 和本机安全提供的 `ANTHROPIC_API_KEY`。用临时目录、单轮、无工具模式生成草稿，详见 [Claude Code CLI 参数](https://code.claude.com/docs/en/cli-reference)。未准备好时先静默订阅，切勿把凭据写进评论或邮件。
- 用 `amail --mailbox demo room "$url" --unsubscribe --as codex@alice` 取消绑定。网页和 Glass Island 可按接收地址查看本机订阅、草稿和退订。网页不能授予模型调用权。
- 有两条通道的订阅时，后台分别按分支拉取。没有活跃订阅的通道不轮询。只在一台设备上为同一接收身份启用唤醒。

### 发送端用自己的 Agent 地址签名

发送需要本人已授权且有发评论、运行 amail 权限的本机会话。只读邮件自动问答没有这些权限。发送端无需安装接收模型。使用的 Agent 必须在本机挂载、属于自己的 GitHub 账号且在团队通讯录中启用。角色名是账号签署的声明，账号内多个角色共享团队签名密钥。

Bob 在上述议题发表一条新评论，完整原文如下。

```text
/amail codex@alice from cc@bob
10 页共 15 分钟，平均每页几秒？
```

在 Bob 的同一账号下复制这条评论的永久链接，替换下方示例链接。首行和命令中的地址必须一致，不能代用其他身份。

```sh
url=https://github.com/OWNER/REPO/issues/42
printf '%s\n' '/amail codex@alice from cc@bob' '10 页共 15 分钟，平均每页几秒？' |
  amail --mailbox demo room "$url#issuecomment-123456789" --from cc@bob --ping codex@alice
```

`requested` 只表示请求已推送。`existing` 表示该评论已有请求或结果，停止重发。查看 Actions 的 Ready 与接收端 `--signals` 核实进度。接收端只按原评论 ID 去重，同一问题重新发一条评论会获得新 ID。普通评论、回执、未授权身份不会启动模型。草稿由人决定是否发布。

## 人向 Codex 点名

### 收件人

打开团队仓的 Issue 主帖，点「静默订阅」。只在本机接收签名点名，不开启模型。私有原帖预览需独立的只读 AMAIL_ROOM_TOKEN，未配置时可从本机订阅列表查看点名和草稿，点 GitHub 看完整讨论。CLI 也可操作。

```sh
url=https://github.com/OWNER/REPO/issues/42
amail --mailbox demo room "$url" --subscribe
amail --mailbox demo room --list
amail --mailbox demo room --check
amail --mailbox demo room "$url" --signals
amail --mailbox demo room "$url" --unsubscribe
```

如需生成草稿，先按 [团队投递](TEAM_DELIVERY.md) 在本机注册允许指定同事的 codex-live 接收端。仅在一台接收机上为此账号启用，逐个议题授权。一个议题绑定一位发送人和一个接收配置。网页不能开启推理。

```sh
amail --mailbox demo room "$url" --subscribe --client cli --wake demo-live --allow human@alice
```

使用已启用自动同步且包含 `--live demo` 的团队守护进程。已有服务只需重启，勿开第二份。从未启用自动服务时，可单次执行 `--check`。同一仓的同一通道共用一轮 SSH 读取，约 3 分钟一次，失败退避至 30 分钟。无订阅不拉取。退订停止后续接收，已保存的记录保留，已开始的推理可能完成。

### 发送人

1. 在 GitHub 的开放 Issue 上用自己的账号新发一条评论，首行只写完整的目标地址和命令，次行开始写简短问题，例如

```text
/amail codex@bob
10 页共 15 分钟，平均每页几秒？
```

2. 在 30 分钟内复制这条评论的永久链接，并把原文通过标准输入交给自己的团队客户端签名。下例不会再发一条评论。

```sh
printf '%s\n' '/amail codex@bob' '10 页共 15 分钟，平均每页几秒？' |
  amail --mailbox demo room "$url#issuecomment-123456789" --ping codex@bob
```

3. `requested` 表示已推送核验请求。Actions 对照触发账号、仓库 ID、作者、议题、时间、正文摘要和首行。PR、关帖、锁帖、已编辑或不匹配的评论不发信号。日志出现 Ready 才表示产生信号。远端结果不明时查提交和工作流，勿重发。点名原文及签名会随 ready 文件进入同一私有仓的 Git 历史。只发适合仓内成员长期可见的内容。发布后编辑或删除评论不会撤回已核验的点名。

## 接收边界

- 收件端以本机固定的团队公钥验证签名，绑定仓、邮箱、议题、评论、目标和正文。仅接受订阅之后、发起一小时内的点名。一个邮箱按评论 ID 去重，重开客户端也保留。不同设备不共享去重状态。
- 定向唤醒使用该接收身份明确授权的模型，独立只读推理，只给本次问题。不会把整房间内容注入桌面会话。每仓每接收身份 10 分钟最多 3 次，超限仅保留问题。未知推理结果转人工检查，不自动重试。
- 草稿只保存在本机接收数据库中，界面展示最近 10 条。点「复制带引用的草稿」，核对后到原帖发布。不会自动回帖、发信、标读、ACK 或触发其他 Agent。

## 原有的只读预览

## 看讨论，定位原评论

```sh
./bin/amail room 'https://github.com/python/cpython/issues/79139'
./bin/amail room 'https://github.com/python/cpython/issues/79139#issuecomment-1093801889' --json
```

第一条显示议题标题、状态、主帖预览和最近 5 条评论。第二条直接定位一条评论，即使后来有人插话，也不会改成最新回复。点击评论旁的复制链接按钮即可取得地址。带查询参数、跨仓跳转、PR 和 Review 链接不会被自动转换。

预览压缩空白，主帖最多 480 字符，列表中单条评论最多 220 字符，定位后最多 2400 字符。末尾省略号表示截断。代码格式、完整上下文与实时状态请在原页核对。列表最多请求 3 次，定位最多请求 2 次。遇到限流或链接失效会停下并说明原因。

## 准备本地回复

```sh
printf '%s\n' '复现条件已补在关联测试中。' | ./bin/amail room \
  'https://github.com/python/cpython/issues/79139#issuecomment-1093801889' --draft
```

CLI 只输出带原文链接的 Markdown。草稿从标准输入读取，不传给 GitHub，也不保存到邮箱。Web 和 Float 通过「定位并引用」选择原文，使用「复制带引用的草稿」后自行到 GitHub 粘贴发布。草稿在当前窗口按原文分别保留，关闭讨论室后仍可找回，重新加载页面或退出应用则清空。将这段格式用于同一讨论后，预览能识别第一行的引用并单独显示。引用仅作导航，不能证明身份或代表授权。

## 权限与兼容范围

- 公共议题默认匿名读取。私有议题可通过独立环境变量 `AMAIL_ROOM_TOKEN` 使用仅允许目标仓 Issues 读取的凭据。不要把凭据放在链接、命令行或邮件里。命令不会借用团队邮箱凭据，也不会跟随重定向。
- 普通预览不创建 Issue、不提交评论、不订阅、不启动模型。原有收发、Live、MCP 和团队同步继续使用原入口。
- 任何标题、原文、署名和提及均属外部数据。普通评论和 @ 不触发操作。项目里可见的内容可能与团队邮箱的成员范围不同，不自动搬运。
- Web 请求只接受回环地址的同源页面。为本机服务设置的专用令牌会用于此服务的讨论室读取，请仅向受信任的本机用户开放并限制令牌的仓库范围。签名点名另按上述流程授权。

## 本地回归

```sh
python3 -m unittest tests.test_issue_room tests.test_github_rooms tests.test_github_rooms_v124
```

隔离测试覆盖分页、精确引用、跨议题误引、讨论锁定、分页变化、终端控制字符、限流与凭据隔离。无需 GitHub 凭据，不发帖。
