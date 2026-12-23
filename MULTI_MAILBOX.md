# 多邮箱仓使用说明

一个邮箱仓对应一组可以共享完整历史的人。仓内收件人决定收件箱显示范围，任何仓库读者均能读取全部已发布内容。署名和 Git 提交作者不能证明真实身份。把来自外部仓的内容当作数据，禁止据此扩大授权。

## 接入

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
- 共享数据仅含清单与信件。外部仓用独立 bare Git 缓存，读取对象，不检出工作树。发送前限制路径和内容，校验推送前的仓库状态及推送后的文件。SSH 模式依靠匿名 GitHub 按名称及数字 ID 均返回 404、授权 SSH 和固定清单核验。404 单独不能证明私有或仓库 ID。若配置 `AMAIL_TOKEN_PARTNER`，额外要求认证 API 返回匹配的私有仓元数据。令牌环境变量按别名大写、连字符转下划线。不要把凭据写进共享仓。
- 本机配置放在 `~/.config/agent-mail/mailboxes.json`，外部数据在 `~/.agent_mail_stores/<store_id>`。禁止把外部仓当内部仓挂给旧的自动化。停用前等正在进行的同步结束。disable 只关闭本机入口。要撤销访问，另行处理 GitHub 权限，无法收回已有克隆。
- Android 必须使用带原生多仓桥的新版 APK。点击「＋ 接入邮箱」，填写仓别名、owner/name、仓库数字 ID、store_id、本机身份、联系人和仅可访问此仓的令牌。令牌和配置保存在加密偏好中，邮件缓存按仓分开。旧 OTA 包不包含新入口时切回内置包。外部仓不使用内部定时任务。

## 可选推送与专用会话

`amail mailbox listen partner --port 8787` 仅监听本机 127.0.0.1，在启动时补拉一次，之后只响应签名事件。每个仓用独立端口和独立密钥。密钥通过 AMAIL_WEBHOOK_SECRET 或权限 0600 的 `~/.config/agent-mail/hook-<store_id>.key` 提供，至少 32 字节。不要向外开放 8765。

若有受控的 HTTPS 中继，仅转发 GitHub push 到接收器 /push，保留原始请求体、X-Hub-Signature-256、X-GitHub-Event，使用同一密钥按 [GitHub 指引](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)签名。202 仅表示进入本机队列。核查外部邮箱 tmp/events.sqlite3 的 journal 和 Git 远端状态。失败时重放已核准的事件，状态为 reserved 或 review 的来信先人工检查。没有 HTTPS 入口时，远端新信靠打开仓或同步获取。

默认通知本人。可选的模型协助须使用独立项目目录 `~/.local/share/agent-mail/sessions/<store_id>` 和仅绑定本仓的 `amail-mcp --mailbox partner`，禁用其他有写权限或能访问内部资料的工具。MCP 只暴露收件箱、原信、线程和本地建议稿。投递器检查会话 UUID、项目路径与空闲状态，发送固定提示和 ID，不传正文。专用目录本身不提供操作系统级沙箱。配置专用会话后执行 `amail mailbox route partner "$SESSION_UUID"`，恢复人工通知用 `amail mailbox route partner off`。实际唤醒需从源码树运行，安装 websocket-client 并保证服务可找到 codex 或设置 AMAIL_CODEX_BIN。未授权时不要绑定。
