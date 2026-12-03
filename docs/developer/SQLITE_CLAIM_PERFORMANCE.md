# SQLite Claim 性能复测

## 持久性模式

`FFA_CLAIM_DURABILITY` 保留原配置名和默认值 `strict`。受管 AstrBot 进程统一对
有文件的业务 SQLite 写连接启用 WAL。Strict 采用 FULL，Balanced 采用 NORMAL。
Balanced 要求实际 Python 的 `sqlite3.sqlite_version_info >= (3, 51, 3)`。
Balanced 保留 Claim Ledger 的后台 Checkpoint，并由同一进程中的协调线程处理
其余 SQLite 文件的 PASSIVE Checkpoint。只读离线维护工具和内存临时数据库
不在受管业务写连接范围内。
系统崩溃或突然断电可能丢失近期已提交的 Inbox、Claim、Outbox、权限、
撤回记录及记忆事务。如果发送意图和回执同时丢失，现有恢复机制无法从本地
证明一次发送曾经发生。平台重投或重新提交事件时仍可能出现重复回复。
对仍有发送意图、缺少回执的记录，恢复为 `uncertain`，禁止自动重发。
进程异常退出恢复测试无法验证断电耐久性。

### 连接入口清单

| 数据库或组件 | 持久化入口 |
| --- | --- |
| Inbox、回复 Outbox | `communication/onebot_inbox.py`、`communication/reply_outbox.py` 的同步短连接及写批次 |
| Claim Ledger、兼容 SeenMessages | `gateway/dedup.py` 的长期写连接及短查询连接，`gateway/claim_checkpoint.py` 的 PASSIVE 连接 |
| 身份映射、权限与记忆任务 | `core/identity.py`、`memory/runtime.py` 的独立 SQLite 短连接 |
| QQ、Lark 撤回映射及提醒 | `adapters/onebot_retraction.py`、`adapters/lark_retraction.py`、`reminders/reminders.py` |
| AstrBot 核心存储、知识库、FAISS 文档索引及跟踪 | 原生 SQLAlchemy / aiosqlite、同步迁移、trace store |
| Mem0 历史、Qdrant 本地集合、LivingMemory 消息及图存储 | SDK 的 sqlite3（`history.sqlite3` 和集合内的 `storage.sqlite`）、插件的 aiosqlite，以及重建时附加的 shadow graph |
| 运维检查和备份文件 | `fat_fish_management/data_integrity.py`、`controller.py`、`instance.py`，由独立命令打开 |

`fat_fish_management/run_chat.py` 在导入 AstrBot 前安装
`fat_fish.core.sqlite_policy.managed_sqlite`。通过 sqlite3 或 dbapi2 打开的
受管连接在首次业务事务前配置。通过同一入口执行的 ATTACH 会配置新 schema。
离线 `VACUUM INTO` 生成的导出副本将在作为业务库打开时配置。
可设置 `FFA_SQLITE_AUDIT=1` 记录各连接的库名、schema 及实际 PRAGMA。
独立工具及通过其他 SQLite 驱动直接打开数据库的扩展需纳入部署审计。

| 连接 | 旧策略 | 当前 Strict | 当前 Balanced |
| --- | --- | --- | --- |
| Claim Ledger | WAL + FULL 或 NORMAL | WAL + FULL | WAL + NORMAL |
| Inbox、Outbox | FULL，依各模块原有 journal 设置 | WAL + FULL | WAL + NORMAL |
| 其他受管业务 SQLite | 依模块设置或 SQLite 缺省值 | WAL + FULL | WAL + NORMAL |

Balanced 下协调线程按文件检查未 checkpoint 的页数及页大小，积压时退避，
到达硬水位后的常规写入返回 `SQLITE_BUSY`。长读事务释放后恢复准入。
该机制使用 SQLite 自己的 PASSIVE 操作。图重建临时目录在维护完成后由
LivingMemory 清理，协调线程不保留这类数据库的长期开启句柄。

Ledger 的业务读取只有按主键读取发送状态。每次同步读取单行，立即关闭
Cursor 和 Connection，读取期间无 await。慢查询输出事务生命周期告警。
外部 SQLite 进程持有的读事务由其连接拥有者释放。无法从应用连接中断外部快照。

软水位为 1 MiB，触发后台 PASSIVE。未完成的工作退避重试。硬水位为
32 MiB，直到有新的完整 Checkpoint 才允许再试一个事务批次。
物理文件可能保留高水位供 SQLite 重用，且检查后允许单批产生增量。
发生保护时返回显式数据库错误。普通聊天的异步准入与回复 Claim 遇到该错误会
在原协程中重试，保留原事件和已生成的结果。发送结算有单独的批次和 1 MiB
额外 WAL 预算，重试的单位仅为数据库状态更新。信号量限制同时重试的操作数。

受管 QQ 私聊和群聊事件在 AstrBot 解析消息和入队之前写入
`private/onebot-inbox.sqlite`。原始 OneBot 载荷记录机器人、会话和消息 ID，
恢复时仍由 AstrBot 原生适配器解析。等待或处理中断的事件在连接恢复后重放，
由 Claim Ledger 继续负责业务幂等。未确认已完成的入站重放可能重新调用模型。
若首条回复已结算为已提交或不确定，恢复会结算入站记录并跳过模型，避免重新发送。
崩溃前未发送的后续回复段在这种情况下可能缺失。
网关管理指令执行前记录操作开始。恢复时发现该标记与未完成事件，会将处理中的
入站 Claim 结算为 `uncertain` 并告警，避免重复执行可能已生效的管理操作。
Inbox 上限为 256 条，单条编码上限为 256 KiB。超限时记录告警并拒绝该事件。
Inbox 的入队、结算清理和管理操作标记共享有界写批次，提交成功后调用方才继续。
批次继承进程的同步模式和原有状态转换。
OneBot v11 WebSocket 未规定逐事件确认和重投，所以在本地成功落盘前断开或
达到容量上限仍可能丢入站事件。备份和恢复时须妥善保存 Inbox 中的原始消息。
QQ 原生回复使用独立的 `*.reply-outbox` SQLite 文件，发送前提交意图，
返回后先持久化回执，再写入 Claim Ledger。启动时有回执的待结算回复可恢复为
`submitted`，仅有意图的回复进入 `uncertain`。恢复过程只操作数据库。
最多允许 256 条待结算，达到上限后记录告警并拒绝新发送。旧 Ledger 仅保存
散列键的 `processing` 记录缺少可查询的关联信息。若同一事件再次提供操作 ID，
可将对应的遗留记录结算为 `uncertain`，期间不会重新发送。其余散列记录保留原有去重语义。

OneBot v11 的 `echo` 用于关联 WebSocket 请求与响应，`get_msg` 需要已知
`message_id`。SnowLuma 的群聊和私聊历史接口存在，但目前没有验证可用稳定
操作 ID 查询发送结果。平台提交和回执落盘之间仍可能崩溃，这类记录进入
`uncertain` 后可能最终没有回复。无法在该窗口保证严格的 exactly-once。
参见 [OneBot WebSocket](https://github.com/botuniverse/onebot-11/blob/master/communication/ws.md)
和 [OneBot API](https://github.com/botuniverse/onebot-11/blob/master/api/public.md)。

切换前应使用 SQLite Online Backup API 备份，然后打开备份执行
`PRAGMA integrity_check` 并验证恢复。回退时切回 `strict` 后重启，
保留当前 Ledger 及其 WAL。尚未达到生产切换条件。

使用生产实例的 Python 执行
`python diagnostics/backup_claim_ledger.py <当前Ledger> <受控备份目录中的新文件>`。
该命令读取包含已提交 WAL 事务的快照，对备份以及单独恢复的副本执行完整性检查，
并验证恢复副本包含 Ledger 的 `delivery` 表。备份目录必须预先存在，
以便在同一文件系统内发布，并避免覆盖已有备份。非 Windows 平台通过硬链接发布。

基线为 `01d42f1`。探针使用生产 `SeenMessages`、真实 SQLite 和独立临时数据库。每轮同时释放 1、2、5 或 10 个已经启动的线程，每个场景分别使用不同 ID 和同一个 ID。每轮验证成功领取数分别为并发数和 1。每波使用新 ID，因此相同 ID 场景仍需要一次持久化写入。

## 2026-12-03 全局策略 Windows HDD 对照

两个隔离实例使用同一 HDD、同一初始数据、2 个物理 CPU 核、4 GiB、
SQLite 3.51.3、AstrBot、DeepSeek、Mem0 和模拟 OneBot。Strict 提供
本轮 WAL + FULL 基线。每个场景各一波，共 46 条消息／模式。计时截止于
模拟 OneBot 完成发送。小样本的 P95 和 P99 通常等于最大值。

| 场景 | Strict P50 / P95 / P99 / 最大，ms | Balanced P50 / P95 / P99 / 最大，ms |
| --- | ---: | ---: |
| 单人 | 6390 / 6390 / 6390 / 6390 | 4735 / 4735 / 4735 / 4735 |
| 5 人／4 秒 | 5735 / 6297 / 6297 / 6297 | 5250 / 6156 / 6156 / 6156 |
| 10 人／4 秒 | 6812 / 8891 / 8891 / 8891 | 6203 / 7407 / 7407 / 7407 |
| 10 人／6.5 秒 | 5031 / 6422 / 6422 / 6422 | 4750 / 5922 / 5922 / 5922 |
| 10 人／4 秒，重叠记忆写入 | 5344 / 6672 / 6672 / 6672 | 5828 / 6454 / 6454 / 6454 |
| 10 人同时 | 4750 / 5968 / 5968 / 5968 | 5860 / 6531 / 6531 / 6531 |

两种模式均收到全部有效回执，零丢失、零重复。后台任务确实与发送重叠，
记忆任务观察到的完成耗时分别为 2329 ms 和 1672 ms。Balanced 的
10 人／4 秒错峰超过 6.5 秒，不能据此放行生产。

| 探针 | Strict 样本数，P50 / P95 / P99，ms | Balanced 样本数，P50 / P95 / P99，ms |
| --- | ---: | ---: |
| Inbox COMMIT | 75，177.34 / 571.40 / 1518.29 | 78，0.06 / 72.50 / 793.00 |
| Ledger COMMIT | 166，70.54 / 423.14 / 749.90 | 171，0.05 / 64.30 / 384.43 |
| Outbox COMMIT | 84，198.65 / 1115.99 / 1361.41 | 107，0.03 / 73.36 / 341.15 |
| Memory governance COMMIT | 206，28.97 / 495.25 / 1176.97 | 285，0.02 / 44.16 / 106.30 |
| Inbox 批处理及写线程等待 | 92，19.38 / 442.04 / 1300.72 | 92，34.00 / 75.16 / 635.94 |
| Claim 批处理及写线程等待 | 92，17.36 / 125.45 / 574.36 | 92，15.41 / 28.33 / 225.21 |
| Outbox 批处理及写线程等待 | 138，206.32 / 1192.18 / 1972.42 | 138，40.52 / 136.27 / 162.74 |
| Claim 完整调用 | 92，73.26 / 274.79 / 1110.18 | 92，18.58 / 324.39 / 538.52 |
| DeepSeek 前台请求 | 46，731.70 / 1128.72 / 1416.20 | 46，754.97 / 1191.89 / 1255.43 |
| 模拟 OneBot 发送 | 46，1.10 / 7.79 / 74.65 | 46，0.94 / 1.78 / 3.19 |
| Ledger 后台 PASSIVE | 无独立 Worker | 45，102.11 / 718.82 / 1565.27 |
| 回复节奏等待 | 46，1751.92 / 3502.83 / 3650.99 | 46，3499.06 / 5202.57 / 5412.68 |

COMMIT 统计只计数据库事务提交。写线程指标包含批处理等待，
不含异步调用方尚未把工作提交给批处理器的耗时。Ledger COMMIT 同时覆盖
准入和结算，Memory 样本来自 governance 数据库的事务。后台并发和批次
合并使两种模式的事务数不同。单样本慢链路 7407 ms 中，入站 Claim
539 ms、记忆增强 698 ms、DeepSeek 970 ms、OneBot 发送 3 ms。
入站准入返回到记忆增强开始间有约 3.7 秒尚未被现有探针细分。
该消息的发送前节奏等待为 0 ms。全样本中回复节奏等待本身仍可超过 5 秒。
带网关与线程池时间点的 10 人／4 秒复测为 5641 / 6469 / 6469 / 6469 ms，
原先的准入后停顿未复现。此次最慢消息耗时 6469 ms，其中回复节奏等待
5144 ms、DeepSeek 625 ms、Outbox 业务调用 313 ms（其中 COMMIT
0.06 ms）、模拟 OneBot 发送约 6 ms。这波权限和撤回登记线程池排队最大
分别为 11.23 ms 和 3.81 ms。一次复测达标不足以消除原波次的超标记录。

原始隔离实验目录为 `storage-chat-647c6ef77756492eb33356f457f1c508`
和 `storage-chat-88e0c6b64e744183822e0d77b1953461`。
实际 NVMe 连接审计观察到 AstrBot 核心／知识库、Inbox、Outbox、
身份、QQ 撤回和 governance 连接均使用 WAL，Strict synchronous=2，
Balanced synchronous=1。HDD 的长期 Claim 写连接另经探针直接核对。
独立测试验证短连接、Cursor、附加库和长读事务释放后的 WAL 背压恢复。
使用实际 Mem0 SDK、Qdrant 本地持久化和 aiosqlite 工作线程直接读回
PRAGMA，三者在 Strict 为 WAL + FULL，在 Balanced 为 WAL + NORMAL。
每种模式正常停机后发现的 10 个 SQLite 业务文件均为 WAL，
`PRAGMA integrity_check` 全部返回 `ok`。

Balanced 进程故障注入使用真实 AstrBot、DeepSeek 和模拟 OneBot。
入站事件 `777001070` 在 Inbox COMMIT 后异常退出，重启后恢复并得到
唯一回执 `1777001070`。事件 `777001071` 在 Outbox 保存回执
`1777001071` 后、Claim 结算前异常退出，重启后只执行数据库对账。
两个 Ledger 操作各有一条 `submitted` 回执，回执回放期间未增加前台
DeepSeek 请求或 OneBot 重复发送。首次回执测试的模拟器先收到了发送动作，
未等待进程随后断开，补跑使用原崩溃数据库和断点标记验证了重启行为。
该测试只覆盖进程异常退出。
SQLite、Claim、Inbox 和 Outbox 的 21 项回归与通信及 Mem0 网关的
67 项回归通过。临时附加数据库对两种模式均有直接连接测试。

## 调用链

| 路径 | 事务及状态 |
| --- | --- |
| 普通入站及管理入站 | `runtime.admit` / 网关 → `begin_delivery("ingress", …)` → 查旧 `seen` 键并原子插入 `delivery` 的 `processing` |
| 普通回复 | `runtime.reply` → `asyncio.to_thread(begin_delivery)` → 同一原子插入，使用回复的独立 scope 和 operation ID |
| 主动发送、提醒、专项指令 | `runtime.send`、提醒分发或网关 → 同一 `begin_delivery`，由调用路径提供 scope |
| 完成、失败及状态读取 | `finish_delivery` 按预期状态更新或删除。 `delivery` 在独立短连接上读取已提交状态 |
| 旧 `claim` 接口 | 同批处理事务内清除过期项、查重、插入并裁剪 `seen`，保留旧键对当前 Claim 的拦截 |

运行中的网关使用一条长期 WAL 写连接执行整个批次，锁覆盖事务以及连接的打开和关闭。每个批次仍使用 `BEGIN IMMEDIATE`，只有提交成功后才返回结果。失败回滚。未显式打开网关生命周期的调用保持短连接路径。保持原有 16 条批上限、4ms 聚合窗口、SQLite 锁等待上限和提交耐久性。

## Linux WSL，2 核及 4GiB

每种组合四波。单位 ms，单请求栏为 P50 / P95 / P99 / 最大，波次栏为整波 P95。样本少，P99 接近最大值。

| 路数 | ID | 基线单请求 | 修改后单请求 | 基线 → 修改后整波 P95 |
| --- | --- | --- | --- | --- |
| 1 | 不同 | 2477.3 / 7319.5 / 7319.5 / 7319.5 | 631.8 / 1125.2 / 1125.2 / 1125.2 | 7319.6 → 1125.4 |
| 1 | 相同 | 1507.9 / 1898.0 / 1898.0 / 1898.0 | 966.3 / 1162.3 / 1162.3 / 1162.3 | 1898.3 → 1162.5 |
| 2 | 不同 | 1415.5 / 1987.1 / 1987.1 / 1987.1 | 912.9 / 1491.0 / 1491.0 / 1491.0 | 1987.3 → 1491.2 |
| 2 | 相同 | 1094.2 / 1438.5 / 1438.5 / 1438.5 | 702.2 / 724.5 / 724.5 / 724.5 | 1438.7 → 724.7 |
| 5 | 不同 | 905.1 / 1703.0 / 1703.1 / 1703.1 | 505.5 / 598.8 / 599.2 / 599.2 | 1703.6 → 599.7 |
| 5 | 相同 | 697.2 / 776.9 / 777.0 / 777.0 | 544.1 / 626.1 / 626.2 / 626.2 | 777.1 → 626.5 |
| 10 | 不同 | 811.5 / 1119.6 / 1119.6 / 1119.6 | 589.1 / 711.5 / 712.0 / 712.0 | 1120.9 → 712.6 |
| 10 | 相同 | 740.0 / 815.4 / 815.6 / 815.6 | 555.3 / 756.4 / 756.7 / 756.7 | 815.9 → 756.8 |

10 路不同 ID 基线的 P95，Python 锁 0.002ms、连接创建 0.141ms、BEGIN 0.227ms、单条 SQL 0.049ms、事务上下文退出 865.764ms、连接关闭 274.025ms。修改后稳态移除写连接创建和关闭，显式 COMMIT P95 为 706.356ms。同 ID 的 COMMIT P95 为 750.540ms。去掉热路径逐批关闭可以减负，剩余瓶颈仍是该 WSL 存储环境的持久化提交。毫秒级目标在此环境未达成。

## Windows 对照

每种组合二十波。单请求统计顺序同上，单位 ms。

| 路数 | ID | 基线单请求 | 修改后单请求 | 基线 → 修改后整波 P95 |
| --- | --- | --- | --- | --- |
| 1 | 不同 | 41.0 / 49.0 / 49.8 / 49.8 | 15.1 / 16.7 / 17.5 / 17.5 | 49.0 → 16.7 |
| 1 | 相同 | 30.6 / 32.3 / 34.8 / 34.8 | 15.5 / 16.5 / 16.8 / 16.8 | 32.3 → 16.5 |
| 2 | 不同 | 30.8 / 36.7 / 47.9 / 47.9 | 15.2 / 16.5 / 16.6 / 16.6 | 36.7 → 16.6 |
| 2 | 相同 | 31.0 / 43.5 / 44.0 / 44.0 | 15.3 / 15.9 / 16.0 / 16.0 | 43.5 → 16.0 |
| 5 | 不同 | 31.8 / 34.7 / 38.3 / 38.3 | 14.9 / 16.0 / 16.1 / 16.1 | 34.9 → 16.2 |
| 5 | 相同 | 30.8 / 32.8 / 40.2 / 40.2 | 15.0 / 15.9 / 16.5 / 16.5 | 32.9 → 16.1 |
| 10 | 不同 | 30.2 / 31.9 / 34.7 / 34.8 | 15.4 / 30.9 / 31.1 / 31.2 | 32.2 → 31.4 |
| 10 | 相同 | 29.4 / 34.6 / 74.9 / 75.2 | 28.7 / 31.4 / 31.7 / 31.8 | 34.7 → 31.6 |

修改后 Windows 10 路不同 ID 的 P95，线程池提交到 worker 启动 0.574ms，批聚合实际壁钟 27.692ms，入批到开始执行 SQL 27.937ms，COMMIT 3.100ms。聚合实际壁钟包含定时器及线程调度超时量。入批到 SQL 包含聚合、写锁及 BEGIN，不能将这些指标直接相加。Linux 提交耗时远大于聚合窗，保留批处理有助于同波分摊同步提交成本。

设置 `PYTHONPATH=src` 后运行 `python diagnostics/measure_sqlite_claim.py --directory <目标文件系统目录> --rounds 20`。诊断记录线程池排队、聚合、入批到 SQL、Python 锁、连接、BEGIN、SQL、COMMIT 或隐式事务退出、关闭、单请求及整波耗时。测试数据库放在实际目标卷上，避免用内存盘代替持久化测试。

正确性回归覆盖同 ID 并发竞争、不同 ID、重开、retryable 后重新领取、submitted 条件更新、事务失败回滚、其他连接持写锁时的隔离和子进程提交后直接退出。子进程退出后的 `processing` 继续阻止重复领取，保留现有状态机语义。
