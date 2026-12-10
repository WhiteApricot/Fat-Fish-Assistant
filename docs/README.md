# 肥鱼助手文档

## 用户文档

- 安装与使用：[快速开始](QUICK_START.md)、[功能总览](FEATURES.md)、[B 站功能](FEATURES.md#b-站)、[聊天指令](COMMAND_REFERENCE.md)、[账号与权限](PERMISSIONS.md)、[长期记忆](MEMORY.md)。
- 运维与数据：[日常运维](OPERATIONS.md)、[故障排查](TROUBLESHOOTING.md)、[加密换机](MIGRATION.md)、[数据与隐私](DATA_AND_PRIVACY.md)。

## 平台与外部服务

- [Windows QQ](SNOWLUMA_WINDOWS.md)、[飞书](LARK.md)。
- [DeepSeek 联网、文件和语音](DEEPSEEK_CHATBOT.md)、[外部依赖与版本](DEPENDENCIES.md)。

## 开发者文档

- [当前架构与数据边界](developer/ARCHITECTURE.md)、[消息处理、权限与投递](developer/MESSAGE_FLOW.md)、[当前记忆系统](developer/MEMORY_ARCHITECTURE.md)、[LivingMemory 运行接口](developer/LIVING_MEMORY_RUNTIME.md)。
- [Provider 契约与生命周期](developer/PROVIDER.md)、[接口与扩展入口](developer/EXTENDING_FFA.md)、[插件兼容性](developer/PLUGINS.md)。
- [SQLite 持久性与恢复](developer/SQLITE_CLAIM_PERFORMANCE.md)、[开发流程](developer/DEVELOPMENT.md)、[文档与工程治理规范](developer/DOCUMENTATION_GUIDELINES.md)、[技术债](developer/TECHNICAL_DEBT.md)。
- [QQ 与飞书运行机制](DUAL_PLATFORM.md)、[长期记忆启用与恢复](MEMORY_OPERATIONS.md)、[工程阶段与依赖](ROADMAP.md)。

## DeepSeek Harness 桌面设置

安装本机设置插件后，从「聊天」启动、重启或关闭肥鱼助手，打开 AstrBot 或 SnowLuma，管理 QQ 和飞书名单。从「Bilibili」管理账号和自动活动。健康检查位于「聊天」设置和「Bilibili → 账号」底部。操作见 [运维指南](OPERATIONS.md#deepseek-harness-桌面管理)。
