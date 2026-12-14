# 长期记忆启用与恢复

先在私聊发送 `/memory status`。如果实例已启用、只有当前会话关闭，在获准的会话发送 `/memory on` 即可。群管理员开启前请告知群成员。

## 启用

1. 确认 AstrBot 的提取模型和 Embedding Provider（把文字转换成可检索向量的服务）可用。Windows 安装向导提供可选的「本地长期记忆检索」组件。
2. 停止肥鱼助手，备份 `instance/private/ffa-living-memory.json`。参照[配置示例](../examples/config/ffa-living-memory.json)，把 `enabled` 改为 `true`，保留已有模型和其他设置。需要[网页内容卡](MEMORY.md#网页内容卡)时，再把 `content_cards` 改为 `true`。
3. 启动实例后用 `/memory status` 查看状态。发一条可以长期保留的信息，等回复送达后，用 `/memory search 关键词` 检查是否已经记录。同一身份已绑定多个平台时，可在另一个获准的私聊执行同样的查询。
4. 启用内容卡后，发一个公开链接请肥鱼助手阅读。阅读成功并有可用摘要时会尝试建卡。B 站的公开卡可用于推荐和日总结。

主人可在已认证的私聊中使用 `/bili feedback <B 站链接> <评价>`，将明确评价提交到当前身份的私聊记忆。评价以规范 B 站链接记录来源，可与同一身份下的阅读证据一同召回。该指令无需联网，且独立于内容卡与兴趣配置。

## 在 AstrBot 中管理私聊记忆

1. 在自己的设备登录 AstrBot，进入 LivingMemory 插件的管理页面。请在 90 秒内把本页给出的 `/memory panel 授权码` 指令发给肥鱼助手私聊。不要使用他人发来的指令，这会让对方的页面获得你的记忆管理权限。
2. 点击「已授权，打开我的记忆」。可以按关键词、编号搜索，查看卡片来源、摘录、版本和索引状态，或测试关键词召回。仅显示当前获准的个人私聊记录。需要在聊天里直接新增事实时，使用 `/memory remember 文本`。
3. 在详情中更正个人事实。修改摘要需要重新读取原文。删除前请仔细核对预览，确认后无法撤销。保存后用 `/memory search 关键词` 核对当前结果。
4. 使用后点击「断开」。授权 10 分钟后到期，刷新页面需要重新授权。全局画像、独立外部接口、批量导入和底层配置写入未开放。脱敏清单仅包含本页条目的类型、长度等信息，不能用作备份。

## 故障恢复与备份

- **能聊天但没有记忆**。等待插件初始化，再查看 `/memory status`。若仍未就绪，检查模型配置、检索服务和插件日志。
- **启动时提示 DIRTY 或索引校验失败**。保留数据库、索引和日志。先恢复对应的 Embedding 服务，再通过[安装向导修复](QUICK_START.md#重复安装与修复)。需要恢复索引时，缺少该服务会阻止聊天启动。
- **暂时停用**。要关闭整个实例的长期记忆，停止实例，在私有记忆配置中关闭 `enabled`，再重新启动。只暂停当前聊天的记忆时，用 `/memory off`。

备份使用受管停机流程，保留记忆配置、卡片记录、插件数据和索引。恢复使用与备份匹配的受管发行物。 [备份与恢复](OPERATIONS.md) · [运行与存储接口](developer/LIVING_MEMORY_RUNTIME.md)

Linux 无界面实例可在 AstrBot 配置中设 `dashboard.enable=false`。受管 Dashboard 登录信息由宿主账户保护。Windows 使用 DPAPI，Linux 使用实例私有目录内的 0600 文件。

LivingMemory 无法打开本地数据库时，先检查磁盘与文件权限，再查看部署端的 [SQLite 配置说明](developer/LIVING_MEMORY_RUNTIME.md#配置与数据库)。

## SQLite 持久性

通过环境变量 `FFA_CLAIM_DURABILITY` 选择肥鱼助手的 SQLite 写入策略。默认 `balanced` 使用 WAL + NORMAL，`strict` 使用 WAL + FULL。核对运行解释器实际加载的 SQLite 版本至少为 3.51.3。插件数据库的持久性另按固定版本与宿主策略核验。操作系统崩溃或突然断电时，近期已提交的事务可能丢失。 [SQLite 持久性与 Checkpoint](developer/SQLITE_CLAIM_PERFORMANCE.md)
