# 按功能找实现

从[架构](ARCHITECTURE.md)了解各进程如何配合。知道要改哪个功能时，直接查下表。[源码地图](MODULES.md)列出每个文件负责什么、主要类和函数在哪里。下表的测试名位于 [tests](../../tests/)，按文件名运行的方法见[开发与测试](DEVELOPMENT.md)。

## 跟一条消息

1. 先确认平台事件有没有进入[消息接入](MODULES.md#消息接入)。比对平台、账号、会话和消息编号，尤其留意群聊、引用和附件。QQ 和飞书各自的字段转换见[平台适配](PROVIDER.md)。
2. 沿[消息处理流程](MESSAGE_FLOW.md)查看角色、命令和聊天分流。斜杠命令直接解析。自然语言可以用模型判断意图，实际提交仍由程序核对参数和权限。排查重复回复时，同时查原消息是否已经提交操作、是否还有普通回复在排队。
3. 如果入口已经受理，改用任务号查后台执行、保存结果和发送记录。平台已受理、文件传输完成、用户已看到消息是三个不同的事实。修改重试策略时要确定是哪一步失败。

| 要改什么 | 从哪里读 | 优先运行的用例 |
| --- | --- | --- |
| QQ、飞书、图片和引用 | [平台差异](MODULES.md#平台差异) · [接入新平台](PROVIDER.md) | `test_dual_platform.py`、`test_onebot_inbox.py`、`test_native_lark.py`、`test_native_media.py` |
| 命令、帮助、角色、群聊权限 | [命令分派](MODULES.md#命令分派) · [权限](MODULES.md#权限) · [二次确认](ARCHITECTURE.md#二次确认规范) | `test_communication.py`、`test_command_intent_context.py`、`test_work_trusted_group.py` |
| 模型上下文、人格、回复与工具 | [聊天网关](MODULES.md#聊天网关) · [模型与工具](MODULES.md#模型与工具) | `test_communication.py`、`test_reply_outbox.py` |
| 记忆、历史查询和迁移 | [记忆架构](MEMORY_ARCHITECTURE.md) · [长期记忆运行过程](LIVING_MEMORY_RUNTIME.md) | `test_memory_gateway.py`、`test_memory_runtime.py`、`test_memory_cutover.py` |
| 提醒、定时推荐、任务重试 | [提醒](MODULES.md#提醒) · [后台运行](BACKGROUND_RUNTIME.md) · [SQLite 任务领取](SQLITE_CLAIM_PERFORMANCE.md) | `test_timed_recommendations.py`、`test_external_task_store.py`、`test_sqlite_claim.py` |
| B 站视频、字幕、搜索、摘要 | [阅读流程](BILIBILI_READING.md) | `test_bili_read.py`、`test_bili_subtitle_catalog.py`、`test_bili_subtitle_tracks.py`、`test_bili_daily_summaries.py` |
| B 站评论、投稿和回执 | [互动流程](BILIBILI_INTERACTION.md) · [外部平台](MODULES.md#外部平台与受控执行) | `test_bili_comment_publication.py`、`test_pending_publication_intent.py`、`test_external_bili_receipts.py` |
| 电脑任务、文件和引擎会话 | [Work 全流程](WORKER_PROTOCOL.md) · [Windows 执行端](MODULES.md#windows-任务执行) | `test_work_session_router.py`、`test_work_delivery_recovery.py` 和 [Worker 测试](../../worker/windows-worker/tests/) |
| 桌面设置、启动、升级与恢复 | [管理运行时](MANAGEMENT_RUNTIME.md) · [桌面入口](MODULES.md#桌面入口) · [Linux](LINUX.md) | `test_management.py`、`test_work_desktop_settings.py`、`test_dsh_windows.py`、`test_linux_deployment.py` |
| 插件、工具和新增功能 | [插件生命周期](PLUGINS.md) · [市场事务与兼容审核](MARKET.md) · [源码入口](MODULES.md#市场插件与原生接口) · [扩展步骤](EXTENDING_FFA.md) · [依赖版本](../DEPENDENCIES.md) | 按入口选上面的测试，并给新功能补一条成功和一条拒绝用例 |

## 提交前

依照[文档规范](DOCUMENTATION_GUIDELINES.md)更新实现说明和[用户指南](../README.md)。更改命令时一起检查菜单、具体用法、权限表和失败提示。针对外部组件的改动，注明依赖版本、适配位置和恢复方式。
