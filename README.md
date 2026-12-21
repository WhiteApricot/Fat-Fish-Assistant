# 肥鱼助手 · Fat-Fish-Assistant

肥鱼助手可以在 QQ 和飞书里聊天、记提醒、读文件。接入 B 站后，你还能让它找视频、整理动态、定时推荐内容。想从聊天里取电脑文件或查看屏幕，可以再安装 Windows Worker。

## 第一次使用

Ubuntu 24.04 x86-64 用户请看 [Linux 单机部署](Linux/README.md)。日常使用仅支持一个运行中的业务实例，换机前先停用旧主机上的核心和自动启动。

1. Windows 10/11 x64 用户请看 [Windows 一键启停](Windows/README.md)。[旧版安装说明](docs/QUICK_START.md)保留供查阅，安装和迁移向导暂不维护。
2. 根据需要接入 [QQ](docs/LLBOT.md)、[飞书](docs/LARK.md)，也可以[同时使用两个平台](docs/DUAL_PLATFORM.md)。
3. 在机器人私聊发 `/role` 看身份，发 `/help` 看当前能用的指令。需要管理权限时，按[账号与权限](docs/PERMISSIONS.md)验证主人身份。

| 想做的事 | 从这里开始 |
| --- | --- |
| 改聊天方式、设置提醒、了解记忆 | [聊天指令分类](docs/COMMAND_REFERENCE.md) · [使用模式](docs/commands/CHAT.md#使用模式) · [长期记忆](docs/MEMORY.md) |
| 管理群聊、调整桌面设置 | [独立管理面板](docs/OPERATIONS.md#独立管理面板) · [设置与日常管理](docs/OPERATIONS.md) · [权限表](docs/PERMISSIONS.md) |
| 安装插件、设置工具范围或反馈问题 | [安装与审核](docs/OPERATIONS.md#安装市场插件) · [排查插件冲突](docs/TROUBLESHOOTING.md#市场插件) · [问题反馈](docs/OPERATIONS.md#反馈插件问题) · [数据与隐私](docs/DATA_AND_PRIVACY.md#市场插件源码与适配) |
| 查视频、发动态、看推荐 | [B 站指令](docs/commands/BILI.md) |
| 了解小红书实验功能与登录限制 | [小红书指令](docs/commands/XHS.md) |
| 从手机访问自己的电脑 | [连接 Windows 电脑](docs/WORK_WINDOWS.md) |
| 备份换机或处理故障 | [迁移](docs/MIGRATION.md) · [排查问题](docs/TROUBLESHOOTING.md) · [数据与隐私](docs/DATA_AND_PRIVACY.md) |

## 开发与部署

[开发者入口](docs/developer/README.md)按改动目标列出源码和测试。服务端可部署在 Ubuntu 24.04 x86_64，参见[依赖与安装](docs/DEPENDENCIES.md)。[Windows Work](docs/WORK_WINDOWS.md) 支持同机配对和远程实例连接。

[全部文档](docs/README.md) · [后续方向](docs/ROADMAP.md) · [第三方声明](THIRD_PARTY_NOTICES.md) · [许可](LICENSE)
