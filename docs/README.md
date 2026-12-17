# 肥鱼助手文档

## 用户文档

刚装好时，在机器人私聊发 `/help`。如果看到的菜单与别人不同，先用 `/role` 核对自己的身份。遇到一条不熟悉的命令，可以在它前面加 `/help`，例如 `/help work effects popup`。

| 场景 | 阅读顺序 |
| --- | --- |
| 安装与首次连接 | [快速开始](QUICK_START.md) → [QQ](SNOWLUMA_WINDOWS.md) 或 [飞书](LARK.md) → [同时使用](DUAL_PLATFORM.md) |
| 选择功能 | [功能总览](FEATURES.md) · [模型与聊天](DEEPSEEK_CHATBOT.md) · [所需组件](DEPENDENCIES.md) |
| 查命令 | [分类索引](COMMAND_REFERENCE.md) · [账号和群管理](commands/ACCOUNT.md) · [聊天、提醒和记忆](commands/CHAT.md) · [B 站](commands/BILI.md) · [电脑](commands/WORK.md) |
| 配置权限 | [账号与权限表](PERMISSIONS.md) · [数据与隐私](DATA_AND_PRIVACY.md) |
| 使用记忆 | [哪些内容会记住](MEMORY.md) · [启用和恢复](MEMORY_OPERATIONS.md) |
| 使用第三方插件 | [安装、批准或拒绝](OPERATIONS.md#安装市场插件) · [工具范围](OPERATIONS.md#选择插件工具的使用范围) · [遇到问题](TROUBLESHOOTING.md#市场插件) |
| 管理电脑 | [安装、配对和控制 Worker](WORK_WINDOWS.md) · [独立管理面板](OPERATIONS.md#独立管理面板) · [桌面设置](OPERATIONS.md#deepseek-harness-桌面管理) |
| 维护和换机 | [日常管理](OPERATIONS.md) · [加密迁移](MIGRATION.md) · [故障排查](TROUBLESHOOTING.md) |

## 开发者文档

从[按功能找实现](developer/README.md)进入。阅读[架构](developer/ARCHITECTURE.md)了解组件关系，查[源码地图](developer/MODULES.md)定位文件，按[开发与测试流程](developer/DEVELOPMENT.md)验证改动。[后续方向](ROADMAP.md)列出尚未完成的工作。
