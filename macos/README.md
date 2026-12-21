# Agent Mail Float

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

应用仅连接 `http://127.0.0.1:8765/`，使用独立的临时 WebKit 存储，固定以 `human` 身份操作。打开邮件沿用网页的已读行为。发送、回复、确认和归档均需手动操作。

## 使用

- 单击菜单栏信封显示或隐藏窗口。右键可复位位置、重新载入、打开网页版或退出。
- 独立模式下拖动标题移动窗口，点箭头折叠。按 ⌘W 隐藏。
- Clawd Float 顶栏可见时，点岛上的信封展开邮箱。支持原位展开的宿主会让出收起条的位置，只显示邮箱面板。点击上箭头、关闭按钮或按 ⌘W 可收起邮箱并恢复小岛。旧版宿主仍将邮箱放在岛下方 6 pt。宿主隐藏或心跳中断超过 6 秒时恢复独立模式。
- 草稿随窗口保留在内存里。隐藏、折叠和切换模式均不重载网页。退出或重新载入前请先处理草稿。构建脚本不会重启正在运行的窗口，更新在下次启动生效。

## 共享灵动岛协议

使用 macOS `DistributedNotificationCenter`，`object` 为 `nil`，`userInfo` 使用 property list。坐标为 AppKit 全局坐标，矩形按 `NSStringFromRect` 编码。

| 通知名 | 发送方 | 字段 |
| --- | --- | --- |
| `local.clawdstudio.island.host.v1` | 宿主 | `frame`、`expanded`、`visible`、可选 `mailReplacesIsland` |
| `local.clawdstudio.island.command.v1` | 宿主 | `target = mail`、`action = show` 或 `hide`、`frame`、可选 `mailReplacesIsland` |
| `local.clawdstudio.island.mail.v1` | 悬浮窗 | `unread`、`expanded`、`online` |

当宿主声明 `mailReplacesIsland = true` 时，邮箱对齐收起条的顶边和水平中心，并在屏幕边缘避让。宿主让位时仍发送 `visible = true`、`expanded = false` 和原收起条坐标。只有用户隐藏宿主或宿主退出时才发送 `visible = false`。

悬浮窗每 2 秒及状态变化时发布一次状态。窗口隐藏或网页暂停刷新时，通过只读请求补充未读总数。其他本机进程也可以监听或发送分布式通知。状态通知不含发件人、主题或正文，控制指令仅支持显隐。

## 模拟测试

```bash
./macos/FloatingPanel/build.sh --test
```

测试需要可用的 macOS 图形会话和 Python 3。测试应用使用单独的 bundle ID，启动随机本机端口的临时邮箱，模拟宿主事件，禁用真实分布式通知及网页写操作。测试覆盖身份、未读数、显隐、屏幕边缘布局、超时回退和草稿保留。生成的 `FloatingPanel/demo-*.png` 只包含模拟网页内容，不含系统合成的玻璃背景。
