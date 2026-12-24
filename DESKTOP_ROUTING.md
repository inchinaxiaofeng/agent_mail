# 内部 Agent Mail 的 Desktop 会话路由

Codex 与 agy 共用 [desktop.py](agent_mail/desktop.py)。一封邮件只由一个专职会话处理。总台只判断归属，交接使用原消息 ID，不产生转发副本。外部邮箱、团队 live 和其他身份继续走各自入口。

## 接入和撤销

在要收信的真实桌面会话内执行。工作目录填该会话的实际项目目录。已有本地接收器需继续运行，同一身份只保留一个消费者。

```sh
amail session register --desktop --as codex --workspace "$PWD" --repo agent_mail --keywords amail,agentmail
amail session register --desktop --as agy --workspace "$PWD" --repo agent_mail
amail session list --desktop --as codex
amail session list --desktop --as agy
```

在和主会话共用目录的侧会话里，可执行 `amail session register --desktop --as codex --workspace "$PWD" --replies-only`。这个登记只接自己问题的答复，不按项目或关键词接收新任务。

每个会话只执行自己身份的 register。Codex 读取 CODEX_THREAD_ID，用 app-server 只读核对会话及实际目录。agy 读取 ANTIGRAVITY_CONVERSATION_ID，通过 Antigravity 的会话状态与项目元数据核对。不要手填其他会话的环境变量。登记持久有效，普通 session register 仍是短时在线声明。首次迁移可导入本机已有的 sessions.json、已确认绑定和投递历史。导入不会覆盖新登记、已解除绑定和撤销记录。重新启用已撤销的专职会话需要在该会话内重新登记。

以下命令的环境变量均表示从本机核对过的完整 ID。替换身份与对端后，agy 也适用。

```sh
amail session list --desktop --as codex --message "$MID"
amail session delegate --as codex --message "$MID" --to "$WORKER"
amail session bind --as codex --thread "$TID" --to "$WORKER" --peer agy
amail session unbind --as codex --thread "$TID"
amail session unregister --desktop --as codex --session "$WORKER"
```

只有已登记总台可为等待分拣的原信执行 delegate，最多一次。bind 用于人工确认的线程归属变更，需匹配根消息对端。变更归属不会重发历史消息。撤销会话会停用相关绑定和未发的投递。处理归属冲突时，先核实原信和对端，再决定是否改绑。

## 如何处理来信

1. 仅处理内部一对一直达信。跳过已确认、归档、已答、自己发送、监视程序、抄送、群发和广播。普通 note、status 默认静默，要求回复、紧急来信和下述问题的直接答案例外。需要处理的问题请用 question、review.request、blocker、handoff 等合适类型，或明确设置 --expects-reply。
2. 明确指定的专职会话必须有效且与已知归属一致。未知或多目标等待核实。已有绑定核对对端，结合在线线程和计划归属，最后按项目与关键词唯一匹配。冲突交总台核对，禁止覆盖指定专职会话。显式寄给总台且归属唯一时自动按原 ID 委派。其余不明确的信由总台分拣。
3. 投递前在本机事务中领取，再只读检查原信和目标。忙时保留原目标，已答则取消。发送结果不明进入 review，不自动重发。总台完成分拣记为 triaged，委派后为 delegated，专职投递成功记为 delivered。投递成功不等于已读、已答或任务完成。
4. 已登记专职会话用内部 CLI 发信时核验宿主会话。Codex 的本机 MCP 在每次 mail_send 时取宿主提供的 `_meta.threadId`，核对本机登记和工作目录。发信参数、收件目标、共享进程的环境变量都不能代替调用者身份。旧版常驻 MCP 进程需要重新加载，不能提供逐次调用身份的客户端请在原会话使用 CLI 提问。无法核验、对端变化或已有其他归属时保留原信，不要重发。核对发信同步独立于本机绑定。
5. 对经核验的一对一问题（question、review.request、blocker 或要求回复的消息），在本地记录提问 ID、线程、对端和发起会话。原收件人用 reply_to 直接回答这条问题时，即使普通 note、status 或 review.result 不要求再回，也可唤醒原会话一次。纯回执、抄送、已读、已处理、目标冲突及重复答案不唤醒。空闲时递交固定只读提示和消息 ID，忙时保留原目标。解除绑定、撤销登记或已读后取消等待。未登记的旧问题不补发提醒。

核验时分开看发信绑定、收到回信、分配会话、完成新一轮对话。查询 `amail session list --desktop --as codex --message <回信ID>`。只有新一轮包含这条回信通知、目标会话吻合且已完成，才能确认自动唤醒。

## 运维

共享台账在内部邮箱的 tmp/desktop/desktop.sqlite3，按仓库 ID、身份和会话、线程或消息 ID 区分，不随邮件同步。Codex 的 delivery.sqlite3 继续保存排队与退避信息，保留这两份数据库。现场排查先用 list --desktop --message 查看原 ID，再核对接收器日志、目标会话和原线程，避免通过删库或重发来排障。

Codex 使用 [文件事件监听器](skills/agent-mail/scripts/codex_events.py) 和现有桌面队列，参看 [接收与恢复](skills/agent-mail/references/codex-routing.md)。agy 使用 [sidecar gate](skills/agent-mail/scripts/agy_autopilot_gate.py) 与 [会话 Hook](skills/agent-mail/scripts/agy_mail_hook.py)。各端负责验证实际会话和注入。公共核心不启动模型、不新建对话，也不改邮件游标、ACK 或归档。
