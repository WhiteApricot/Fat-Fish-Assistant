# LivingMemory 运行接口

AstrBot 管理 LivingMemory 插件的初始化和关闭。FFA 的 [MemoryRuntime](../../src/fat_fish/memory/runtime.py) 保存作业和授权状态，通过 [LivingMemoryAdapter](../../src/fat_fish/memory/living_memory_adapter.py) 在宿主事件循环调用引擎。

引擎负责提取、存储、索引与检索。排查“已写入却找不到”时，需要分别核对引擎文档、向量索引和 FFA 发布状态。

[固定来源](../../manifests/sources.json) · [FFA 记忆架构](MEMORY_ARCHITECTURE.md)

## 接口与宿主生命周期

`open_living_memory` 查找已激活的固定版插件，等待 `initializer.ensure_initialized()`，校验实际 Embedding Provider 和配置 ID，并在宿主循环上预热。`LivingMemoryAdapter` 接收来自记忆工作线程的 `add`、`scan`、`search`、`search_keywords` 和 `delete`。

调用以 `run_coroutine_threadsafe` 回到 AstrBot 异步循环。适配器为引擎文档保存 `ffa_id`、`ffa_scope_id`、`ffa_operation_id` 与到期字段。普通事实提取会检查模型输出形状和敏感内容，直接写入的卡片投影沿用治理库的来源标识。召回要求作用域匹配以及真实向量索引成员关系。删除只作用于指定作用域内对应的文档和索引记录。

## 原生管理页

[受管补丁](../../patches/astrbot_plugin_livingmemory/changes.json) 保留插件页面入口和 AstrBot SDK，独立事件采集继续停用。[页面处理器](../../src/fat_fish/memory/page_api.py) 在插件初始化时注册固定版本的 49 个路由声明，停止时按处理器对象清理。只提供状态的 readiness 不需要聊天授权。私密查询另注册 POST 入口，避免在 GET 参数传递令牌。上游直接操作引擎的处理器不参与请求。

页面挑战码仅用于私聊确认，不能换取数据。页面会话令牌独立随机生成，绑定 Dashboard 用户名、当前运行时和已确认的私聊身份。10 分钟到期或重载后失效。[查询投影](../../src/fat_fish/memory/page_queries.py) 只显示具备有效来源、私聊主体匹配且当前可见的发布记录。统计、版本记录、同次提取关系及检索追踪沿用这个边界。原生全局画像、外部访问、原始导入、跨范围整理和全局配置写入均未开放。

显式新增使用 explicit_fact，跳过模型提取。更正校验范围修订、当前目标和在途作业。永久删除的预览绑定条目、操作编号和范围修订，重新核验后在同一个事务中阻断全部目标，随后清理索引。会话及预览只保存在进程内。新旧操作沿用同一治理库。测试见 [页面契约](../../tests/test_memory_page_contract.py) 和 [卡片治理](../../tests/test_memory_card_management.py)。

## 持久作业与范围

成功送达的合格用户发言进入 FFA 治理队列。经过核验的内容卡、反馈和公开经历使用来源事件键直接写入。生活偏好和普通聊天事实由获准的后台模型调用提取。提取可参考同一作用域、同一说话者当前可见且仍获授权的少量已知事实，以抑制重复。该上下文仅用于提取。FFA 在写入前保存稳定操作 ID，并在收到引擎记录后核对 scope、来源和卡片版本。发布状态决定证据可见性。

### 收据丢失与撤权恢复

当引擎写入后丢失收据，后台从该操作 ID 对账。发布和修复时核对文档在向量索引中的实际成员关系，并通过上游索引持久化接口完成写盘。已发布记录按当前修订和授权校验，未完成的操作清除该操作对应的孤立记录再重试。权限撤销、显式删除及重置先阻断证据读取，再异步清理索引和来源。清理仍受作业重试及重启恢复机制管理。

### 卡片与跨平台范围

内容卡以稳定 ID 和版本关联到独立索引记录。同一摘要可来自不同页面或会话，各自保持独立证据。命中后从受管治理库取摘要、有限摘录及链接，发送前复核作用域、来源授权、卡片版本和有效期。

Bilibili 以核验后的目标地址精确定位已发布卡。公开互动只查当前 Bot 的公开卡，并以当次匿名核验得到的内容版本复核可以引用的细节。登录后取得的阅读结果仅提交给获准的主人私域，禁止用于公开推荐、评论或日总结。公开视频卡只有观看回执、没有实际概括或没有可核验的当前公开依据时，调用方按本轮问题补读。LivingMemory 继续负责索引，FFA 负责版本和用途授权。

`MemoryRuntime` 持有作业生命周期、权限和作业状态。`ContentCards` 通过同一治理数据库及引擎边界完成精确查卡、公开回顾和索引修复。它在返回前核对卡片版本、来源、当前授权及实际索引成员关系。引擎参数来自宿主已注册的插件，适配入口只接收宿主上下文和可选的关闭回调。 [卡片查询与修复](../../src/fat_fish/memory/content_cards.py) · [后端接口](../../src/fat_fish/memory/backend.py)

## 并发与故障

实例启用记忆时，FFA 在 AstrBot 宿主内启动 LivingMemory。实例关闭记忆时，插件保持已注册状态，跳过初始化与索引打开。普通聊天流程可以先运行。FFA 归一化文档及查询向量，通过上游按作用域限定的 FAISS 检索获得语义候选，沿用原始余弦分数门槛、召回时限及注入预算。显式关键词查询优先使用上游的作用域内文本检索，向量结果作为补充，FFA 对结果执行全词命中和证据复验。引擎未就绪、模型失败或查找超时按现有普通聊天分支降级。已启用记忆的实例初始化失败后，网关等待 5 秒再允许重试。普通聊天在后台触发恢复，显式记忆命令等待同一次初始化完成。网关关闭后停止重试。停止时先排空网关的业务调用方，再停止 FFA Worker，由插件生命周期收尾持久化及后台任务。

## 升级边界

适配器聚焦于插件与 FFA 之间的生命周期、认证作用域、稳定 ID、索引读写和恢复接口。平台准入、外部操作、命令、卡片及发布治理属于 FFA。受管模式关闭插件原生事件采集、主动注入与其他独立读写入口，停用额外的图谱、原子、衰减、自动清理及合并策略。停机备份由 FFA 统一管理。只在固定版本缺少可复用接口时维护必要的小型上游补丁。升级需复核补丁、Provider、SQLite/FAISS 和跨重启回归。

使用固定宿主和实际引擎验证同摘要不同来源、权限隔离、删除与重启对账。合成向量和模型输出可用于重复故障测试。小样本真实 Provider 验证结合实例许可单独执行。 [启用与恢复](../MEMORY_OPERATIONS.md)

## 配置与数据库

受管样例以 `migration_settings.sqlite_journal_mode=wal` 启动插件，避开固定版 LivingMemory 在 Windows 上自动探测 `.wal_probe.db` 时遇到的文件锁问题。如果存储不适合 WAL，停止宿主后，在 `data/config/astrbot_plugin_livingmemory_config.json` 将该值设为 `delete`，重启并通过插件日志和 `/memory status` 查看状态。

插件数据库和 FFA 治理数据库的日志模式分别配置。备份验证同一停机点的治理库、插件文档及索引，并使用匹配的发行描述符恢复。 [插件配置样例](../../examples/config/plugins/astrbot_plugin_livingmemory_config.json) · [SQLite 持久性与恢复](SQLITE_CLAIM_PERFORMANCE.md)

启动和重启时，管理器会在确认进程和端口归属后再等最多 120 秒。实例心跳的 memory_status 为 ready 或明确 disabled，且 core_loaded 为真，才报告 core_ready。starting、unavailable 或缺失证据不会报告就绪。超时保留聊天进程，通信在线与记忆可用分别显示。心跳只检查记忆运行时、配置和本机服务健康，不生成向量或调用付费模型。
