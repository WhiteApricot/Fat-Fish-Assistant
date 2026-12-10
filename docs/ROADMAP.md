# 工程阶段与依赖

## 阶段编号

稳定阶段使用 `FFA-N01` 至 `FFA-N08`。历史 P1–P6 编号用于定位当时材料。子阶段沿用其父阶段的接口和依赖。

## 固定实施顺序

| 编号 | 阶段 | 目标与依赖 |
| --- | --- | --- |
| FFA-N01 | 记忆系统改造 | 已合并。提供隔离的长期记忆和获准的跨平台公开经历，为 N02 提供基础。 |
| FFA-N02 | Bilibili 接入 | 依赖 FFA-N01，复用成熟插件，形成 QQ、飞书、Bilibili 三平台联合运行。 |
| FFA-N03 | 命令框综合管理器 | 在前三平台边界稳定后建立统一的命令框入口和管理接口，供 Work 与后续可视化界面复用。 |
| FFA-N04 | Windows 本地 Work | 依赖 FFA-N03，建立本地执行、权限和任务协议。 |
| FFA-N05 | 远端 Linux Worker 接入 | 依赖 FFA-N04 的任务协议，验证 Chat/Core 与远端 Worker 协作。 |
| FFA-N06 | 可视化综合管理器 | 等待 FFA-N03 至 FFA-N05 稳定，复用已有管理与任务接口。 |
| FFA-N07 | 插件兼容层与其他社交平台 | 基于已稳定的平台、任务和权限接口，扩展插件兼容及新平台。 |
| FFA-N08 | 长期维护 | 在前述阶段后持续开展，无固定结束时间。 |

### FFA-N01 · 记忆系统改造

目前以 [LivingMemory 接入架构](developer/MEMORY_ARCHITECTURE.md)为准。默认在私聊回复送达后异步筛选可记忆内容；跨平台共享以账号绑定和授权为边界。旧的结构化记忆探索保留在历史分支，未纳入正式运行架构。

### FFA-N02 · Bilibili 接入

Bilibili Provider 负责原生认证、对象标识、API 与回执转换。Core 管理统一身份、权限、记忆、持久调度与操作账本。隔离 DeepSeek Harness Runtime 负责已准入的复杂读取、内容选择与证据摘要。共享 Chat Core 负责对话理解及公开互动草拟。DeepSeek Harness 桌面插件提供 Bilibili 和聊天设置。具体能力和运行边界见 [Provider 说明](developer/PROVIDER.md)。

在明确授予范围和额度后，可主动读取公开内容并记录已观看视频、已读取内容、确认完成的操作及形成的兴趣。账号授权、私有数据访问和任何外部写入需明确许可。主人手动要求发布须预览和确认；符合当前预授权的自主发布与互动可自动执行。发送前复核权限及额度，发送后取得可核对的平台证据。结果未知时保留待对账状态，避免重复写入。

### FFA-N03 · 命令框综合管理器

用简单命令框提供平台与 Provider 状态、Persona、Memory、Permission、Task、Plugin 和基础配置的查看与管理。建立统一命令、权限检查和返回结果约定。可视化界面安排在 FFA-N06。

### FFA-N04 · Windows 本地 Work

确定性任务直接执行，复杂任务交给 Agent。DeepSeek Harness 是复杂任务执行引擎。规划本地任务执行、文件与进程操作、截图、日志获取、状态查询、取消、结果回传、长任务和权限控制。验收任务在完成、取消、失败后均有可查询的结果。

### FFA-N05 · 远端 Linux Worker 接入

Chat/Core 负责身份、授权和任务协调，Worker 在获准范围内执行。设计 Task Router、任务提交、状态同步、日志回传、文件传输、取消、在线状态、故障恢复与安全认证。Windows 本地 Work 和 Linux Worker 尽量遵循统一任务协议，明确能力协商与重连后的状态核对。

### FFA-N06 · 可视化综合管理器

复用已稳定的管理和任务接口，提供平台及 Bot 状态、Memory、Persona、Permission、Task、Local Work、Remote Worker、Plugin、日志、配置、健康检查及更新、迁移、恢复入口。

### FFA-N07 · 插件兼容层与其他社交平台

建立正式 Plugin Compatibility Layer，统一接入 Persona、Memory、Principal、Permission、Task、Notification、Activity 和 Provider/Agent 生命周期。逐步接入小红书、抖音、微博及后续平台。优先复用成熟插件。第三方能力必须经 Core 校验身份、权限、记忆范围和主动行为。

### FFA-N08 · 长期维护

持续处理缺陷、性能与稳定性、固定依赖升级、上游兼容、安全修复、平台 API 变化、迁移工具、用户反馈、文档与小规模增强。较大的架构变更须另立目标与验收标准。
