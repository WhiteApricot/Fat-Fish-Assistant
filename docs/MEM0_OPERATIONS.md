# Mem0 记忆启用与回滚

Mem0 与 QQ、飞书连接由同一个 AstrBot 进程管理。正式启用前核对 QQ 与飞书账号状态、模型配额、BGE 冷启动和持久 Qdrant 目录权限。在线数据目录由一个进程持有。部署从全新的 Principal、授权及记忆数据库开始，按现有身份绑定流程重新登记账号。

Linux 无界面实例应在 AstrBot 配置中设置 `dashboard.enable=false`。受管 Dashboard 的本地登录信息由宿主账户保护。Windows 使用 DPAPI，Linux 使用实例私有目录内的 0600 文件。

1. 停止目标实例或建立隔离新实例。保存停机前的应用、插件、配置和实例目录关系。
2. 在目标实例的 Python 环境安装 [Mem0 依赖表](../manifests/mem0-requirements.txt)，运行 `python -m pip check`。预先准备 CPU BGE 缓存并确认服务用户可读。
3. 将 [示例配置](../examples/config/ffa-mem0.json) 放到实例 private 目录，使用单独的 `ffa-mem0-identities.sqlite3` 和 `ffa-mem0/`。通过实例私有 `deepseek-key.txt` 或受控的进程环境配置密钥。
4. 将 `enabled` 设为 `true` 并启动。建立新账号绑定和会话权限。只在授权的测试会话验证收发、确认送达后入库、跨会话召回、群隔离、撤权与重启对账。
5. 所有发布门槛通过后接管流量。记录从启动到 worker 就绪的时长、召回超时、后台积压和恢复情况。

如需回滚，先停止实例，关闭 `enabled` 并保留新目录供对账。重新启动可恢复无长期记忆的聊天。涉及宿主版本、适配器或登录状态的故障，恢复停机前的应用及配置，使用各自独立的数据目录。恢复前确认实例互斥，避免两个进程连接同一平台入口或向量目录。

主人可在已认证的私聊中使用 `/bili feedback <B 站链接> <评价>`，将明确评价提交到当前 Principal 的私域记忆。评价以规范 B 站链接记录来源，可与同一私域内的阅读证据一同召回。该指令无需联网，不创建内容卡，也不更新兴趣配置。

## 受管 SQLite 持久性

生产启动环境使用 `FFA_CLAIM_DURABILITY` 选择 SQLite 持久性策略，
默认 `balanced` 为 WAL + NORMAL。显式设置 `FFA_CLAIM_DURABILITY=strict` 可选择 WAL + FULL。策略覆盖
受管 AstrBot、FFA 业务和记忆任务的 SQLite 文件连接，要求实际运行时
SQLite 至少为 3.51.3。Windows 安装入口为受管 Python 安装固定版本的 SQLite。升级前先停止实例，使用自备解释器时核对其实际加载的 SQLite 版本。操作系统崩溃或突然断电可能丢失近期已提交的事务。
切换前备份及验证恢复，回退时保留数据库及 WAL 文件。
详见 [SQLite 持久性与 Checkpoint](developer/SQLITE_CLAIM_PERFORMANCE.md)。

## 内容卡验收与回退

先在隔离实例验证 `content_cards: true`。已有治理库增量创建卡片表，保持原记忆目录。回退时停服备份，再将该开关设为 `false` 并重启同版程序。待发布卡片停止领取，已经发布的卡片停止注入。保留治理库与向量目录以便对账；回退操作无需删除索引或清空既有数据。旧二进制兼容性需单独核验。
