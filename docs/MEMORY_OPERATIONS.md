# 长期记忆启用与恢复

肥鱼助手使用受管发布物中的 AstrBot LivingMemory 插件维护长期记忆。启用前核对 QQ、飞书和已配置的 Bilibili 账号状态，并确认 AstrBot 的提取模型和 Embedding Provider 可用。平台连接与插件各自初始化，普通聊天可以先就绪。

## 启用

1. 使用受管入口停止目标实例，核对发行物及实例的匹配版本。另建测试实例时使用独立的实例路径、账号配置和数据目录。
2. 按[长期记忆配置示例](../examples/config/ffa-living-memory.json)核对实例 `private/ffa-living-memory.json`。先配置 AstrBot 的模型提供商，再指向实际的 Provider。密钥保留在实例私有配置或受管环境中。
3. 启动实例后用 `/memory status` 查看状态。发一条可以长期保留的信息，等回复送达后，用 `/memory search 关键词` 检查是否已经记录。同一身份已绑定多个平台时，可在另一个获准的私聊执行同样的查询。
4. 启用内容卡后，发一个公开链接请肥鱼助手阅读。阅读成功并有可用摘要时会尝试建卡。B 站的公开卡可用于推荐和日总结。

主人可在已认证的私聊中使用 `/bili feedback <B 站链接> <评价>`，将明确评价提交到当前 Principal 的私域记忆。评价以规范 B 站链接记录来源，可与同一私域内的阅读证据一同召回。该指令无需联网，且独立于内容卡与兴趣配置。

## 故障恢复与备份

长期记忆尚未就绪时，普通聊天可以继续。要关闭整个实例的长期记忆，停止实例，在私有记忆配置中关闭 `enabled`，再重新启动。只暂停当前聊天的记忆时，用 `/memory off`。

备份使用受管停机流程，保留记忆配置、卡片记录、插件数据和索引。恢复使用与备份匹配的受管发行物。 [备份与恢复](OPERATIONS.md) · [运行与存储接口](developer/LIVING_MEMORY_RUNTIME.md)

Linux 无界面实例可在 AstrBot 配置中设 `dashboard.enable=false`。受管 Dashboard 登录信息由宿主账户保护。Windows 使用 DPAPI，Linux 使用实例私有目录内的 0600 文件。

LivingMemory 无法打开本地数据库时，先检查磁盘与文件权限，再查看部署端的 [SQLite 配置说明](developer/LIVING_MEMORY_RUNTIME.md#配置与数据库)。

## SQLite 持久性

生产环境通过 `FFA_CLAIM_DURABILITY` 选择 FFA 的受管 SQLite 写入策略。默认 `balanced` 使用 WAL + NORMAL，`strict` 使用 WAL + FULL。核对运行解释器实际加载的 SQLite 版本至少为 3.51.3。插件数据库的持久性另按固定版本与宿主策略核验。操作系统崩溃或突然断电时，近期已提交的事务可能丢失。 [SQLite 持久性与 Checkpoint](developer/SQLITE_CLAIM_PERFORMANCE.md)
