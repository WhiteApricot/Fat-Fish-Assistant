# FFA 认知记忆后台处理与恢复

普通回合完成后的持久交接由 `CognitiveRuntime` 和 `CognitiveMemoryGateway` 管理。数据库按完整入站事件去重。每个任务保留原始来源、会话、记录时间、权限代次、任务状态和租约。模型请求发出前复核来源及当前权限。写入时再次复核同一租约、引文和候选修订。失败以退避重试，达到租约任务的重试上限后进入死信。撤回清除可关联正文，并使在途分析结果无法发布。

查询向量优先来自回环 BGE。嵌入按模型空间和精确修订存放，模型不可用时保留词法与结构候选。后台补索引和模型任务有并发与批量上限。监控可区分索引缺失、服务未配置、模型超时和任务失败。

停止实例后，可在命令行运行 `python -m fat_fish.communication.operator --private <实例-private-目录> export-memory-erasures <新文件>` 导出当前可信水位。水位文件保存在业务快照与擦除控制目录之外。恢复时提供 `--memory-controls` 和 `--memory-watermark`。恢复过程认证水位及账本，在候选库重放擦除并建立外部控制绑定，再激活目标实例。

[认知架构](MEMORY_ARCHITECTURE.md) · [交付及验收证据](MEMORY_FINALIZATION_AUDIT.md)
