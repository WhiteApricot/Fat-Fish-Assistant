# 长期记忆启用与恢复

肥鱼助手使用受管发布物中的 AstrBot LivingMemory 插件维护长期记忆。启用前核对 QQ、飞书和已配置的 Bilibili 账号状态，并确认 AstrBot 的提取模型和 Embedding Provider 可用。平台连接与插件各自初始化，普通聊天可以先就绪。

## 启用与切换

1. 使用受管入口停止目标实例，核对发行物及实例的匹配版本。另建测试实例时使用独立的实例路径、账号配置和数据目录。
2. 按[长期记忆配置示例](../examples/config/ffa-living-memory.json)核对实例 `private/ffa-living-memory.json`。先配置 AstrBot 的模型提供商，再指向实际的 Provider。密钥保留在实例私有配置或受管环境中。
3. 使用受管升级切换到支持 LivingMemory 的发行物。现有 Principal 和平台账号绑定、群设置、会话历史与业务账本继续使用。长期记忆从空库起步。旧记忆、旧卡片、旧索引及旧记忆作业不进入新库。
4. 启动实例后核对 `/memory status`。用单条授权消息确认送达后入库，再在同一身份绑定的另一会话核对召回。检查普通聊天在引擎尚未就绪时仍可响应。
5. 内容卡按原开关启用。显式读取一条公开链接，等已验证摘要发布后使用 `/memory search` 核对。B 站探索产生的 Bot 公开卡按原有条件用于推荐和日总结。

主人可在已认证的私聊中使用 `/bili feedback <B 站链接> <评价>`，将明确评价提交到当前 Principal 的私域记忆。评价以规范 B 站链接记录来源，可与同一私域内的阅读证据一同召回。该指令无需联网，且独立于内容卡与兴趣配置。

## 故障恢复与备份

记忆引擎不可用时，普通聊天可按已有降级路径继续。需要暂停实例记忆时，可停止实例，在私有记忆配置中关闭 `enabled` 后再启动。恢复时使用与当前数据形态兼容的 LivingMemory 发行物及受管停机备份。停机时确保实例锁和引擎资源已交还，将 FFA 治理库、插件数据、配置及索引作为一致的整体验证。

受管切换进入提交阶段后，恢复只接受当前记忆数据形态。旧数据暂放在实例隔离目录。验收通过后停止实例，通过受管 `retire-memory` 命令清除隔离的旧记忆记录及索引。业务快照继续保留用于平台回读、额度和防重复投递的原生回执与操作状态。

Linux 无界面实例可在 AstrBot 配置中设 `dashboard.enable=false`。受管 Dashboard 登录信息由宿主账户保护。Windows 使用 DPAPI，Linux 使用实例私有目录内的 0600 文件。

肥鱼助手的配置示例对支持 WAL 的本地磁盘显式选择 `wal`，以避开 LivingMemory 2.16.2 在 Windows 上对 `.wal_probe.db` 的文件锁问题。存储无法可靠使用 WAL 时，可在停止 Core 后将 `data/config/astrbot_plugin_livingmemory_config.json` 中的 `migration_settings.sqlite_journal_mode` 设为 `delete`。重启后以插件日志和 `/memory status` 核实。 [上游配置与故障说明](https://lxfight-s-astrbot-plugins.github.io/astrbot_plugin_livingmemory/releases)

## SQLite 持久性

生产环境通过 `FFA_CLAIM_DURABILITY` 选择 FFA 的受管 SQLite 写入策略。默认 `balanced` 使用 WAL + NORMAL，`strict` 使用 WAL + FULL。核对运行解释器实际加载的 SQLite 版本至少为 3.51.3。插件数据库的持久性另按固定版本与宿主策略核验。操作系统崩溃或突然断电时，近期已提交的事务可能丢失。 [SQLite 持久性与 Checkpoint](developer/SQLITE_CLAIM_PERFORMANCE.md)
