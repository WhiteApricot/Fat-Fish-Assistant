# SQLite 持久性与恢复

## 选择持久性模式

在启动进程前设置 `FFA_CLAIM_DURABILITY`，修改后重启。只接受下表中的小写值。

| 值 | WAL 同步级别 | 适用入口 |
| --- | --- | --- |
| `balanced` | NORMAL | [受管聊天进程](../../fat_fish_management/run_chat.py)默认值。要求 SQLite ≥ 3.51.3，后台执行 PASSIVE 检查点。 |
| `strict` | FULL | [独立创建的 SeenMessages](../../src/fat_fish/gateway/dedup.py)在未指定参数和环境变量时的默认值。 |

Linux Core 的主机版本检查对两种模式都生效。[连接策略](../../src/fat_fish/core/sqlite_policy.py)覆盖受管进程中有文件的业务写连接。Claim Ledger 单独协调检查点，其他受管库在 balanced 下共享协调线程。

使用 balanced 时，系统崩溃或突然断电可能丢失近期已提交的 Inbox、Claim、Outbox、权限、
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
| FFA 记忆治理与 LivingMemory | 治理库与插件各持有自己的 SQLite 数据。备份同时核对插件索引及重建所需配置。 |
| 运维检查和备份文件 | `fat_fish_management/data_integrity.py`、`controller.py`、`instance.py`，由独立命令打开 |

`fat_fish_management/run_chat.py` 在导入 AstrBot 前安装
`fat_fish.core.sqlite_policy.managed_sqlite`。通过 sqlite3 或 dbapi2 打开的
受管连接在首次业务事务前配置。通过同一入口执行的 ATTACH 会配置新 schema。
离线 `VACUUM INTO` 生成的导出副本将在作为业务库打开时配置。
可设置 `FFA_SQLITE_AUDIT=1` 记录各连接的库名、schema 及实际 PRAGMA。
独立工具及通过其他 SQLite 驱动直接打开数据库的扩展需纳入部署审计。

## 处理 WAL 积压

Balanced 下协调线程按文件检查未 checkpoint 的页数及页大小，积压时退避，
到达硬水位后的常规写入返回 `SQLITE_BUSY`。长读事务释放后恢复准入。
该机制使用 SQLite 自己的 PASSIVE 操作。兼容维护中的临时图重建目录，协调线程不会保留这类数据库的长期开启句柄。

Ledger 的业务读取只有按主键读取发送状态。每次同步读取单行，立即关闭
Cursor 和 Connection，读取期间无 await。慢查询输出事务生命周期告警。
外部 SQLite 进程持有的读事务由其连接拥有者释放。无法从应用连接中断外部快照。

软水位为 1 MiB，触发后台 PASSIVE。未完成的工作退避重试。硬水位为
32 MiB，直到有新的完整 Checkpoint 才允许再试一个事务批次。
物理文件可能保留高水位供 SQLite 重用，且检查后允许单批产生增量。
发生保护时返回显式数据库错误。普通聊天的异步准入与回复 Claim 遇到该错误会
在原协程中重试，保留原事件和已生成的结果。发送结算有单独的批次和 1 MiB
额外 WAL 预算，重试的单位仅为数据库状态更新。信号量限制同时重试的操作数。

## 恢复入站消息和发送状态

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

## 备份和回退

切换前应使用 SQLite Online Backup API 备份，然后打开备份执行
`PRAGMA integrity_check` 并验证恢复。回退时切回 `strict` 后重启，
保留当前 Ledger 及其 WAL。

使用生产实例的 Python 执行
`python diagnostics/backup_claim_ledger.py <当前Ledger> <受控备份目录中的新文件>`。
该命令读取包含已提交 WAL 事务的快照，对备份以及单独恢复的副本执行完整性检查，
并验证恢复副本包含 Ledger 的 `delivery` 表。备份目录必须预先存在，
以便在同一文件系统内发布，并避免覆盖已有备份。非 Windows 平台通过硬链接发布。

## 离线测量

在仓库根目录使用装好依赖的 Python。下面的命令在独立 PowerShell 窗口运行，测完关闭该窗口即可。选择已有、可写且与目标库位于同一文件系统的测试目录。

```powershell
$env:PYTHONPATH = (Resolve-Path ./src).Path
$env:FFA_CLAIM_DURABILITY = 'strict'
python diagnostics/measure_sqlite_claim.py --directory . --rounds 10
$env:FFA_CLAIM_DURABILITY = 'balanced'
python diagnostics/measure_sqlite_claim.py --directory . --rounds 10
```

[脚本](../../diagnostics/measure_sqlite_claim.py)在指定目录下创建临时库，退出时清理。每组分别用 1、2、5、10 个线程领取相同或不同 ID。同 ID 每轮应只有一次成功，不同 ID 应全部成功。每行 JSON 给出单次领取、整轮耗时、执行器排队和内部阶段的毫秒分位数。阶段可能重叠。比较结果时一并记录模式、解释器、SQLite 版本及存储环境，报告留在仓库外。
