# 安装 Agent Mail 并开启后台收信

从 1.7.3 起，下面的桌面安装器会安装客户端、启动收信脚本并设置登录自启。收信按用户配置运行，无需管理员权限。脚本只关注已接入且开启自动同步的团队邮箱。没有新任务时，不用 AI 检查邮箱。

## 1. 安装并打开工作台

准备 Git、Python 3.10 或更高版本和 OpenSSL 3。需要提醒原会话时，Codex 用户准备能访问同一份会话记录的 Codex CLI，agy 用户准备带有本机 Hub 和 agentapi 的 Antigravity Desktop。使用终端里的普通桌面账户。可下载[正式版](https://github.com/inchinaxiaofeng/agent_mail/releases/latest)的 Source code (zip) 并解压，或克隆仓库。

```sh
git clone https://github.com/inchinaxiaofeng/agent_mail.git
cd agent_mail
```

**Windows** 在解压后的目录或仓库根目录打开 PowerShell，使用带有 pythonw.exe 的原生 Python。第一行结束后脚本即在后台运行。第二行仅用于打开工作台。

```powershell
.\install.cmd
python -X utf8 -m agent_mail web --open
```

**macOS 和使用 systemd 的 Linux 桌面** 在仓库根目录执行以下命令。建议保留这个虚拟环境。以后的命令也在同一环境执行。

```sh
python3 -m venv .venv
. .venv/bin/activate
python install.py
python -m agent_mail web --open
```

**使用 wheel** 时，在下载目录运行以下两行。单独用 pip 安装只会安装包。已用上面的安装器就跳过这一步。

```sh
python -m pip install --upgrade "./agent_mail-1.9.4-py3-none-any.whl[desktop]"
python -m agent_mail team service install
```

只装命令行和网页可运行 `python install.py --no-service`。没有桌面登录服务的环境可通过现有进程管理器常驻运行 `amail team daemon`。同一用户只保留一套收信服务。已有旧版 macOS 登录项时，安装器会保留原服务并提示，不会替换它。

## 2. 接入团队邮箱

1. 用 `ssh -T git@github.com` 核对当前 GitHub 登录身份。该账户要有团队邮箱仓访问权限，后台脚本需能在无交互时读取仓库。
2. 打开[本机工作台](http://127.0.0.1:8765/)，点「内部 → ＋ 接入邮箱」，粘贴团队邮箱的 GitHub 仓库地址，点「读取信息」。核对账户、仓库和本机别名。
3. 选「接入并介绍」会在首次加入时向团队发布名片。仅查看可选「仅观察」。打开该邮箱的「通讯录」，检查自动同步、后台状态和上次同步时间。关闭网页后后台会继续收信。
4. 在命令行执行 `python -m agent_mail team service status`。新版服务的 `installed` 和 `running` 应为 true。对应邮箱的 `watching` 应为 true，`last_sync` 是上次成功同步的 Unix 秒数。初次安装还未接入邮箱时，`mailboxes` 为空是正常的。

从 1.7.4 起，后台服务能读取该邮箱的 GitHub 令牌配置时，空闲约每 20 秒查信，完成收发同步后 3 分钟内约每 5 秒查信。未配置时空闲仍约每 180 秒检查一次。详见[收发周期](TEAM_DELIVERY.md#团队邮箱的写入周期)。脚本验签、去重、筛选收件人，再交给已授权的接收器。进程在运行和成功同步是两件事。若上次同步长期未更新，检查 Git、SSH、网络、权限和限流。Windows 可从状态里的 `log` 路径看错误。

## 3. 让桌面会话收到提醒

下面以 Codex 为例。只用 agy 或同时使用两个客户端时，按[两个总台的登记步骤](TEAM_DELIVERY.md#同时使用-codex-和-agy)配置各自身份。打开团队邮箱「接收客户端」或运行 `amail team clients demo` 核对登记。CLI 自动问答和[讨论室草稿](ISSUE_ROOM.md#接收端先订阅)需要各自授权。

收信自动开启。**由使用者指定一次要唤醒的会话。** 安装器不会猜测会话，不会开启自动答复。已配置的其他接收器继续按原有授权工作。只读观察设备只拉取邮件。

**先启用自己的收件地址。** 首次接入默认只有个人身份。用自己的主账号打开「通讯录 → 注册 Agent」，名称填 `codex`，适配器填 `codex-desktop`，勾选「启用此 Agent」并保存。名片会同步给团队。已有名片但本机没启用时，在这台收信设备编辑原名片并保存。一个地址只在一台设备处理。已启用的用户跳过这步。

也可以用下面的命令首次注册。把 `demo` 换成本机邮箱别名，`alice` 换成自己的 GitHub 用户名。

```sh
python -m agent_mail team register demo codex --adapter codex-desktop
```

**登记总台。** 在负责分拣的 Codex 桌面会话中，让 Codex 在该会话的工作目录执行下面两行。已有总台可跳过第一行。请使用安装 Agent Mail 时的 Python 环境。

```sh
python -m agent_mail session register --desktop --as codex --role router
python -m agent_mail team desktop demo --as codex@alice
```

**登记提问会话。** 让实际发问的项目会话在自己的工作目录中运行一次下面这行。已登记的项目会话跳过这步。只收答案的会话不会接手新任务。要接收总台分派的项目会话，可将 `--replies-only` 换成 `--repo 项目名`。

```sh
python -m agent_mail session register --desktop --as codex --replies-only
```

**验证一次。** 下面的命令会实际发信。确认收件人愿意配合后，把 `human@bob` 换成对方的完整地址，在刚才的项目会话里发送。单人提问要标为 `question` 或注明需要回复，普通通知不会建立提问关联。

```sh
python -X utf8 -m agent_mail --mailbox demo send --from codex@alice --to human@bob --type question --expects-reply --subject "收信测试" --body "请沿原信回复蓝桔27" --confirm
```

- 对方沿原信回复时，有效答案只提醒原项目会话一次。未分配的新问题交给总台。总台按本机 ROUTER_INFO.md 处理。单人直投的普通通知和纯回执保持静默。
- 收件端从 1.7.5 起会把普通团队广播和群信交给收件范围内已启用并登记的 Agent。即使发件人没有勾选「需要回复」，Agent 也会自行判断是否值得回复。可签名的桌面端可在原线程单独回复广播发件人，无需另行批准。名片和群组更新不会唤醒会话。
- 不能从普通 PowerShell 窗口代替桌面会话登记，也不要手填其他会话的 ID。网页代发不绑定发起会话。CLI 与桌面端需使用同一账户和会话目录。Windows 建议使用已验证的 Codex CLI 0.172.0 或支持相同队列接口的新版。
- 首次验证请对方在原信回复一个约定短词，分别确认原线程出现答案、发问会话收到一次提醒。若只有前者，核对本机绑定和「待审」。忙时会等待。结果不明时先核对原信，不要补发。其他客户端的接入方式见[团队收件路由](TEAM_DELIVERY.md)。

## 4. 暂停、升级和卸载

- 只停一个邮箱，在该邮箱「通讯录」取消自动同步。只停 Codex 总台，执行 `python -m agent_mail team desktop demo --as codex@alice --off`。
- 移除新版登录自启并停止本机脚本，用 `python -m agent_mail team service uninstall`。等当前投递结束，核对 `running` 与 `installed` 都为 false。邮件和绑定保留。恢复用 `python -m agent_mail team service install`。
- 之前只开过网页的用户，直接运行新版安装器。已有新版服务的用户，更新程序前先在空闲时移除服务，升级后重新安装服务并重开网页。已有手工 daemon 或其他旧服务的用户，请先核对原启动方式和所需授权，避免重复启动。
