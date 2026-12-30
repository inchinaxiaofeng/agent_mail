# Track 3 报告：信噪比（SNR）、复杂度减法与健壮性优化

- **工作树**：`/Users/marinus/Lab/AgyProjects/AgentMail/work-track3-snr-robustness`
- **分支**：`refactor/snr-complexity-robustness`（基线：`v1.23.1` / `cb22a25`）
- **边界核查**：未修改 `http_server.py`、`http_transport.py`（Track 1）、`macos/FloatingPanel/panel.css`（UI 减法会话 `23b1a573`），未触碰 `/Users/marinus/Lab/agent_mail` 脏工作树及 Fastone `8766` 现网服务，未执行 `git push`。

---

## 一、目标与核心改动摘要

围绕用户原话「改善信噪比和功能复杂度，优化代码提升健壮性」，本次以最小改动完成四件事：

1. **目录控制信彻底降噪（SSOT）**：在 `agent_mail/team.py` 新增 `is_directory_message()` 与 `format_directory_summary()`，将 `amail:directory:v1`（`profile` / `group` 广播）从 `store.list_inbox`、`web._mail_counts`、`web.owner_badges`、`web.mark_all_read`、`web.AgentMailWebAPI.list_messages`、`store._render_messages`、`watch._is_message_eligible`、`mailbox_events.drain` 全部静默剥离。通讯录同步（`team.directory()` / `VerifiedInbox._iter_messages()`）完全不受影响；显式传入 `include_system=true` 或 `scope=system` 时仍可排查，且摘要为可读文本，不再裸露原始缩进 JSON。
2. **唤醒合并、防抖与防乒乓**：
   - 在 `agent_mail/models.py` 统一回执判定（`is_receipt_text` / `RECEIPT_RE`，合并 NFKC 归一与中文顿号 `、`），由 `desktop.py` 与 `team_live.py` 共用；保留既有单封普通广播意图契约（`test_broadcast_is_optional_even_without_a_reply_request`、`test_broadcast_decision_is_per_receiver_and_reply_is_direct` 保持全绿）。
   - `team_delivery.py`：在 `quiet.stage` 之前先过滤 `cc` / `amail:directory:v1`（保留邀请前缀 `PREFIX` 进 `quiet.stage` 以维持被动提醒，再于派发前跳过）；新增 `_coalesce_direct_bursts()` 对同线程、无 `reply_to`、非回执且含需行动消息的突发多信合并为 1 次 leader 唤醒（其余记为 `coalesced` / `burst-merged`，不标已读不标 ACK）；新增 per-thread 滑窗唤醒熔断（600 秒内最多 6 次非 `answer`/`cooperation` 唤醒，超限转 `review`/`thread-wake-limit`）。
   - `room_router.py`：单 tick 内多条新讨论室 / 新动态合并为 1 次 Router 唤醒（原上限 6 次）。
   - `team_client.py`：`last-route.json` 对持续 `waiting`（如 `desktop-busy`）增加指数退避（`15 -> 30 -> 60 -> 120 -> 240s`，上限 `300s`），替代固定 15s 无限重扫。
   - `watch.py`：拦截 `amail:directory:v1` 与 `always_trigger_from` 下的纯回执 `note`/`status`；取锁后对全部 adapter 复查 `is_replied`/`is_acked`/`is_archived` 与控制信（原仅检查 `agy-desktop`）。
   - `project_router.py`：本地 loopback `CreateConversation` 请求显式绕过系统代理（`ProxyHandler({})`）。
3. **底层基础设施收敛与死代码删除**：
   - 在 `agent_mail/platform_compat.py` 新增 `atomic_write_text`、`quarantine_corrupt_file`、`read_json_safe`、`read_json_strict`、`connect_sqlite`（统一 `timeout`、`PRAGMA busy_timeout` 与瞬态锁冲突指数退避重试）。
   - 将 **13/13** 个非 Track 1 `sqlite3.connect` 调用点全部迁移到 `connect_sqlite`（仅剩 `http_server.py` 与 `platform_compat.py` 存在原始 `sqlite3.connect`）。
   - 将 **8/10** 个非 Track 1 手写 `os.replace` 站点迁移到 `atomic_write_text`（保留 `team_service.py` Windows 快捷方式暂存与 `web_reviews.py` `O_NOFOLLOW` 审阅日志）。
   - 删除 3 处确认零引用死代码：`agy_desktop.py:create_conversation`、`platform_compat.py:wait_for_changes`、`router.py:_worker_tie_key`。
4. **JSON 状态健壮性与测试去抖**：
   - 区分**可自愈缓存**（`last-route.json`、`owner.json`、`outbox-window.json`、`visibility-retry.json`、`draft-<id>.json`、`afk.json` → `read_json_safe` 回退默认值并打警告）与**安全锚点/发件队列/元数据**（`verified.json`、`outbox.json`、`send-intent.json`、`.agent_mail.json`、`web_reviews` 事件日志 → `read_json_strict` 转清晰 `ValidationError`，拒绝静默清空）。
   - 损坏的本机节点 cursor（`cursors/<agent>__<node>.json`）在 `_merge_cursor` 与 `web_v1._update_cursor_remove` 中自动隔离为 `.corrupt-<ts>` 后重建，不卡死 `mark_messages` / `mark_all_read`。
   - 损坏的 `tmp/watch/state.json` 不再静默清空（避免全量重放历史邮件与重置熔断），改为隔离备份 `.corrupt-<ts>` 后 fail-closed 抛出 `ValidationError`。
   - `team_delivery.py` 对 `receivers.config` JSON 解析逐行容错，防止单条脏记录拖垮整个 `presence` / `live_receivers` / `_choose`。
   - `review_followup.py` 将 `_events(path)[-1]` 移入 `try` 保护，失败退避改为 `90 -> 180 -> 360 -> 720 -> 1440s`。
   - 修复 `tests/test_watch.py::TestWatchRecoveryAndBrokenPipe::test_stale_running_exceeded_timeout_recovered_in_poll_once` 抖动根因：原测试传入 `timeout_seconds=1` 同时用于 stale 阈值与真实 Python mock 子进程冷启动超时，高负载下易触发 `TimeoutExpired`；改为 `timeout_seconds=60`（`2020-01-01` 仍远超 `60+60s`）。

---

## 二、量化前后对比（实测基准）

> 复现脚本：`/Users/marinus/.gemini/antigravity/brain/939cc3f2-0e37-4b28-b42e-ef7783ba4328/scratch/bench_track3.py`（直接对 `git archive cb22a25 agent_mail` 与当前工作树运行同一批场景，无网络、无大模型调用）。
> 说明：Token 数为按 `JSON 字符数 / 4` 的粗略估算（非真实 tokenizer）；`burst_wakes_for_5_msgs` 的基线值 `5` 取自 `cb22a25` `_drain_locked` 逐条无合并循环的行为（新实现实测为 `1`）；其余指标均为两版本直接执行输出。

### 2.1 收件箱 / 未读角标 / 列表 Payload 降噪（场景：70 条 `profile` + 25 条 `group` 控制包 + 3 条真未读）

| 指标 | 优化前 (`cb22a25`) | 优化后（本工作树） | 变化 |
| --- | ---: | ---: | ---: |
| `unread_count`（侧边栏未读） | 98 | 3 | -95（假未读清零） |
| `attention_count`（待关注） | 98 | 3 | -95 |
| `badge_unread`（`owner_badges` 角标） | 98 | 3 | -95 |
| `total_messages_view`（默认视图总数） | 98 | 3 | -95 |
| `list_all_count` / `list_inbox_count` / `store_inbox_count` | 98 / 98 / 98 | 3 / 3 / 3 | -96.9% |
| `mark_all_read` 写入 cursor 条数 | 98 | 3 | -95 条冗余 cursor |
| `list_all` JSON 字符数 | 61,267 | 1,427 | **-97.7%** |
| `list_all` 估算 Token（`chars / 4`） | ~15,317 | ~357 | **约省 ~14,960 Token/次** |
| 默认列表裸露原始 JSON 条数 | 95 | 0 | **清零** |
| `scope=system` 诊断视图条数 / 裸 JSON 条数 | 无该视图 | 98 / 0 | 完整可查且可读摘要 |

### 2.2 唤醒次数与后台重扫降噪

| 场景 | 优化前 (`cb22a25`) | 优化后（本工作树） | 变化 |
| --- | ---: | ---: | ---: |
| 同线程 5 条突发直发消息唤醒次数（含 1 条需回复 + 4 条补充） | 5（逐条循环） | 1（`coalesced=4`） | **-80.0%** |
| `room_router` 单 tick（3 新讨论 + 3 新动态）唤醒次数 | 6 | 1 | **-83.3%** |
| `room_router` 单 tick prompt 总字符数 | 2,118 | 503 | **-76.3%** |
| `watch` 资格筛选（5 控制包 + 3 回执 + 1 真指令）放行次数 | 9 | 1 | **-88.9%** |
| 10 分钟持续 `desktop-busy` 下 `_route_verified` 重扫次数 | 40（固定 15s） | 6（指数退避） | **-85.0%** |

---

## 三、代码规模盘点与模块职责收敛图

当前仓库规模（工作树实测）：
- `agent_mail/*.py`：67 文件 / 36,679 行（改动前 36,203 行；净增主要来自 `platform_compat.py` 共享健壮性底座、`team_delivery.py` 突发合并与熔断、`room_router.py` 批量合并及 `team.py` 控制信谓词与摘要）
- `agent_mail/static/*`：12 文件 / 14,721 行
- `tests/*.py`：含新增 `test_track3_snr_robustness.py`（基线 79 文件 / 31,960 行）
- `bin/*`：5 文件 / 70 行；`macos/**/*`：14 文件 / 2,359 行；`android/**/*`：42 文件 / 7,863 行

### 3.1 模块职责收敛图（现状 7 个路由/投递文件 → 推荐收敛方向）

```mermaid
flowchart TD
    subgraph Core["核心邮件底座（保留并强化）"]
        PC["platform_compat.py (atomic_write / read_json_* / connect_sqlite)"]
        MD["models.py (Message / is_receipt_text)"]
        ST["store.py (MailStore / list_inbox / cursor)"]
        TM["team.py (directory / is_directory_message / summary)"]
        WB["web.py + mailbox_api.py + web_v1.py (默认过滤控制信)"]
    end

    subgraph RouteCurrent["现有 7 个重叠路由/投递模块 (11,200+ 行)"]
        W["watch.py (3,285 LOC: 轮询+派发+熔断+doctor)"]
        R["router.py (1,573 LOC: Offer/Accept JSON)"]
        TD["team_delivery.py (1,170 LOC: 11 种 adapter)"]
        PR["project_router.py (991 LOC: 项目建会话)"]
        DT["desktop.py (927 LOC: 内部 Desktop SQLite)"]
        TDT["team_desktop.py (543 LOC: 外部 Desktop 桥)"]
        RR["review_router.py (528 LOC: 审阅交办)"]
    end

    subgraph Target["建议下一阶段收敛（3 层）"]
        L1["1. 统一收件过滤与摘要层 (store/team/web)"]
        L2["2. 统一投递与防重账本 (合并 desktop/team_desktop/team_delivery)"]
        L3["3. 薄适配器层 (codex-desktop / agy-desktop / live)"]
    end

    PC --> ST
    MD --> ST
    TM --> WB
    RouteCurrent -. "下轮拍板收敛" .-> Target
```

### 3.2 建议下一刀硬砍 / 合并的高复杂度低频功能清单（供用户决策）

| 优先级 | 模块 / 功能 | 现状行数 / 范围 | 重叠 / 复杂度问题 | 建议动作 |
| --- | --- | ---: | --- | --- |
| P1 | `team_delivery.py` 低频 adapter（`webhook`/`http`/`mcp`/`cli`/`custom`） | 占 `team_delivery.py` 近半分支 | 维护 11 种 adapter 安全校验与分发分支，日常核心仅 `codex-desktop`/`agy-desktop`/`codex-live`/`agy-live`/`human` | 评估迁移或砍掉低频 adapter，主路径缩到 5 种 |
| P1 | `watch.py` 拆解 + 合并重复 AGY 凭据/建会话逻辑 | 3,285 行（最大单文件） | 与 `agy_desktop.py`、`project_router.py` 各自实现一套 `CreateConversation` / 凭据解析 / PID 存活检测 | 统一复用 `platform_compat.pid_alive` 与 `project_router.create_conversation_in_project`；拆出 `watch_adapters.py` |
| P2 | `cooperation.py`（单线程 5 模式 × 5 结果） | 528 行，横向侵入 6 个模块 | 为少数长协作线程引入独立状态机、`version` 指纹与 `digests`，心智成本高 | 若真实使用频次低，建议归档或降级为简单「单次交接」 |
| P2 | `review_followup.py` | 439 行（仅支持 `codex`） | 自起后台线程轮询 `review-decisions/*.json` 并实现多阶段状态机 | 评估并入 `team_desktop` 统一事件驱动，或删去轮询线程 |
| P2 | `room_live.py` + `room_router.py` 双讨论室调度 | 509 + 140 = 649 行 | 两套 GitHub Discussions/Issues 调度器同时挂在 `team_client.py`（git branch vs `github_rooms.sqlite3`） | 二选一收敛（Track 1 推进原生频道线程后可逐步退场） |
| P3 | `mailbox_events.py` webhook 旁路 | 222 行 | 主流程仅复用 `project()` 与 `notify()`，其余 loopback webhook listener 低频且缺完整去噪 | 保留 `project()`/`notify()` 并入基础模块，视需求下线独立 listener |
| P3 | `quiet.py` 与 `router.py` 旧 L1-L5 offer 链路 | 315 + 1,573 行 | `quiet.py` 过滤规则与 `team_desktop` 重复；`router.py` 文件 JSON 状态与 Desktop SQLite 并行 | 待确认是否仍有脚本依赖 `router.py` offer，无依赖则收敛 |
| P3 | 仅测试引用的兼容函数 | `platform_compat.py` 3 个、`project_router.py:resolve_project`、`team.py:verify_messages` | 0 个生产调用方，仅被单元测试引用 | 确认外部脚本无依赖后连同旧单测一并清理 |

---

## 四、验证结果与健壮性回归矩阵

- **新增回归单测**：`tests/test_track3_snr_robustness.py`（覆盖目录控制信过滤/未读与角标一致/`scope=system` 可读摘要、回执统一判定、同线程突发合并、600s 滑窗唤醒熔断、`room_router` 批量唤醒、`watch` 控制信与回执拦截、`team_client` 指数退避、可自愈缓存 vs fail-closed 安全锚点、损坏 cursor 隔离重建、损坏 `watch/state.json` fail-closed 隔离、损坏 `receivers.config` 单行容错、`connect_sqlite` `PRAGMA busy_timeout` + 瞬态锁重试、`atomic_write_text` 权限与无残留临时文件）。
- **定向验证**：`test_team_delivery.py`、`test_team_desktop.py`、`test_team_live.py`、`test_github_rooms.py` 85 passed, 25 subtests passed。
- **全量回归**：`uv run --no-project --with pytest pytest -q` → **`822 passed, 10 skipped, 135 subtests passed in 379.48s (0:06:19)`**（零失败零抖动）。
- **既有测试契约同步**：更新 6 处受预期行为变更影响的测试断言（`test_float_unread.py`、`test_mailboxes.py`、`test_team.py` 适配「目录控制包不计未读/不进默认收件箱」并补 `include_system=True` 校验；`test_github_rooms.py` 适配 `room_router` 2→1 批量合并唤醒；`test_agy_wave1.py` 与 `test_project_router.py` 适配 `build_opener(ProxyHandler({}))`）。

---

## 五、遗留事项（未在本轮改动）

1. `watch.py:2231` / `team_live.py` `subprocess.run(..., timeout=...)` 尚未使用 `start_new_session=True` + 进程组 kill，极端情况下孙进程可能残留；建议下轮单立提交配专门子进程树测试处理。
2. `team_client.py` / `web_reviews.py` 的其余低频状态文件（如 `ai_mail.py:124`、`room_git.py:69`、`room_live.py:70`）建议随下一刀模块裁剪一并接入 `read_json_strict`。
3. 剩余少数历史或本次引入的未用 import（`rollup.py`、`reply_policy.py`、`team_live.py`、`team_runtime.py` 等；`afk.py`/`contact_notes.py`/`mailboxes.py` 已清理）可随下轮代码减法一并清理。
