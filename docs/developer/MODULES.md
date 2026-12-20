# 源码地图

从[改动目标与测试](README.md)进入业务说明。下表按目录列出文件职责，右栏给出可在编辑器中搜索的类或函数。跨进程问题可先用任务编号关联记录，再分别检查服务端和执行端。

[顶层入口](#顶层入口) · [系统基础](#系统基础) · [消息接入](#消息接入) · [平台差异](#平台差异) · [聊天网关](#聊天网关)

[命令分派](#命令分派) · [权限](#权限) · [群内参与](#群内参与) · [人格与偏好](#人格与偏好) · [记忆](#记忆)

[提醒](#提醒) · [模型与工具](#模型与工具) · [代理工具](#代理工具) · [后台任务](#后台任务) · [电脑任务服务端](#电脑任务服务端)

[外部平台与受控执行](#外部平台与受控执行) · [管理与安装](#管理与安装) · [市场插件与原生接口](#市场插件与原生接口) · [构建脚本](#构建脚本) · [桌面入口](#桌面入口) · [环境检查](#环境检查)

[进程与目录](#进程与目录) · [本地模型](#本地模型) · [Windows 任务执行](#windows-任务执行) · [Worker 发行脚本](#worker-发行脚本) · [DSH 桌面桥](#dsh-桌面桥)

[桌面设置插件](#桌面设置插件) · [诊断程序](#诊断程序) · [消息耗时探针](#消息耗时探针) · [包与模型配置](#包与模型配置) · [转发插件](#转发插件)

[权限插件](#权限插件) · [健康插件](#健康插件) · [启动页面](#启动页面) · [提醒插件](#提醒插件) · [Linux 启动示例](#linux-启动示例)


## 顶层入口

目录 `.`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Enable-Full-Dependencies.cmd](../../Windows/Enable-Full-Dependencies.cmd) | 启用完整依赖 | — |
| [Fat-Fish-Assistant.ps1](../../Windows/Fat-Fish-Assistant.ps1) | 分派 Windows 安装、启动与维护 | — |
| [Install-Fat-Fish-Assistant.cmd](../../Windows/Install-Fat-Fish-Assistant.cmd) | 首次安装 | — |
| [Migrate-Fat-Fish-Assistant.cmd](../../Windows/Migrate-Fat-Fish-Assistant.cmd) | 迁移与导入 | — |
| [Windows](../../Windows/) | 登记实例的启动、停止、安装、迁移、补齐依赖入口 | 绑定配置时调用 desktop_controls，旧登记使用 daily-start、stop |
| [ffa.py](../../ffa.py) | Python 命令行管理入口 | — |

## 系统基础

目录 `src/fat_fish/core`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [identity.py](../../src/fat_fish/core/identity.py) | 平台账号、统一身份与群关系 | `IdentityDirectory`、`Role`、`PlatformAccountAlreadyLinked` |
| [local_credentials.py](../../src/fat_fish/core/local_credentials.py) | 本机凭据加解密 | `InitialPasswordFilter`、`Blob`、`save_password` |
| [sqlite_batch.py](../../src/fat_fish/core/sqlite_batch.py) | SQLite 合并写入 | `SQLiteWriteBatch` |
| [sqlite_policy.py](../../src/fat_fish/core/sqlite_policy.py) | 连接参数、持久性与版本要求 | `CheckpointState`、`managed_sqlite`、`durability` |

## 消息接入

目录 `src/fat_fish/communication`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [model.py](../../src/fat_fish/communication/model.py) | 消息、会话与媒体数据结构 | `MessageEvent`、`Conversation`、`MessageRetraction` |
| [onebot_inbox.py](../../src/fat_fish/communication/onebot_inbox.py) | OneBot 入站记录及恢复 | `OneBotInbox`、`InboxAdmission` |
| [operator.py](../../src/fat_fish/communication/operator.py) | 平台管理操作 | `main`、`account` |
| [registry.py](../../src/fat_fish/communication/registry.py) | 发现平台与检查清单 | `ProviderRegistry`、`ProviderDefinition`、`ProviderContext` |
| [reply_outbox.py](../../src/fat_fish/communication/reply_outbox.py) | 保存待送达回复并恢复 | `ReplyOutbox` |
| [runtime.py](../../src/fat_fish/communication/runtime.py) | 连接、授权、收发与投递凭据 | `CommunicationRuntime`、`Connection`、`CommunicationProvider` |

## 平台差异

目录 `src/fat_fish/adapters`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [astrbot_communication.py](../../src/fat_fish/adapters/astrbot_communication.py) | 接入 AstrBot 的平台事件 | `AstrBotCommunication`、`convert`、`create_provider` |
| [bili_astrbot_native.py](../../src/fat_fish/adapters/bili_astrbot_native.py) | B 站原生消息转换 | `create_chat_event` |
| [connection_health.py](../../src/fat_fish/adapters/connection_health.py) | 连接健康判定 | `probe` |
| [group_media.py](../../src/fat_fish/adapters/group_media.py) | 群聊媒体处理 | `GroupMedia` |
| [group_platform.py](../../src/fat_fish/adapters/group_platform.py) | 群聊平台能力 | `GroupPlatform` |
| [lark_communication.py](../../src/fat_fish/adapters/lark_communication.py) | 飞书事件和发送 | `LarkCommunication`、`guard_stream` |
| [lark_forwards.py](../../src/fat_fish/adapters/lark_forwards.py) | 飞书转发消息 | `read_forward`、`get_items`、`message_type` |
| [lark_latency.py](../../src/fat_fish/adapters/lark_latency.py) | 飞书耗时记录 | `LarkLatency`、`attach_native_ingress`、`attach_send_api` |
| [lark_quote.py](../../src/fat_fish/adapters/lark_quote.py) | 飞书引用 | `quote_context` |
| [lark_retraction.py](../../src/fat_fish/adapters/lark_retraction.py) | 飞书撤回 | `LarkRetractions` |
| [onebot_communication.py](../../src/fat_fish/adapters/onebot_communication.py) | OneBot 消息和发送 | `OneBotCommunication` |
| [onebot_files.py](../../src/fat_fish/adapters/onebot_files.py) | QQ 文件收发 | `PrivateFiles`、`PrivateFile`、`PublicResolver` |
| [onebot_retraction.py](../../src/fat_fish/adapters/onebot_retraction.py) | QQ 撤回 | `OneBotRetractions`、`qq_id`、`signed_id` |
| [qq_quote.py](../../src/fat_fish/adapters/qq_quote.py) | QQ 引用上下文 | `resolve_quote_thread` |
| [qq_reply_delay.py](../../src/fat_fish/adapters/qq_reply_delay.py) | QQ 回复间隔 | `supersede_reply` |

## 聊天网关

目录 `src/fat_fish/gateway`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [bili_commands.py](../../src/fat_fish/gateway/bili_commands.py) | B 站命令分派 | `bili_command`、`bili_share`、`bili_comment_command` |
| [bili_publication.py](../../src/fat_fish/gateway/bili_publication.py) | B 站发布入口 | `bili_publication_command`、`natural_bili_publication`、`bili_dynamic_revision_command` |
| [bili_results.py](../../src/fat_fish/gateway/bili_results.py) | B 站结果展示 | `format_bili_task_status`、`format_bili_discovery` |
| [bili_search_intent.py](../../src/fat_fish/gateway/bili_search_intent.py) | 识别 B 站搜索意图 | `classify_new_bili_search`、`wants_next_bili_page`、`wants_bili_search_retry` |
| [bili_services.py](../../src/fat_fish/gateway/bili_services.py) | 组装 B 站服务 | `start_external_reads`、`daily_summaries` |
| [chat_admission.py](../../src/fat_fish/gateway/chat_admission.py) | 判断是否接收聊天 | `admit_chat` |
| [chat_preparation.py](../../src/fat_fish/gateway/chat_preparation.py) | 准备聊天上下文 | `PreparedChat`、`prepare_chat` |
| [chat_turn.py](../../src/fat_fish/gateway/chat_turn.py) | 协调单轮聊天 | `ChatTurns`、`Turn`、`Input` |
| [claim_checkpoint.py](../../src/fat_fish/gateway/claim_checkpoint.py) | 领取记录检查点 | `ClaimCheckpoint`、`ClaimLedgerBusy`、`configure` |
| [dedup.py](../../src/fat_fish/gateway/dedup.py) | 入站去重 | `SeenMessages` |
| [desktop_scope.py](../../src/fat_fish/gateway/desktop_scope.py) | 已绑定主人作用域内的群偏好与工作任务 | `project`、`apply` |
| [desktop_memory.py](../../src/fat_fish/gateway/desktop_memory.py) | 主人记忆、内容卡与更正校验 | `apply` |
| [desktop_settings.py](../../src/fat_fish/gateway/desktop_settings.py) | 桌面设置请求与状态快照 | `desktop_bili_settings`、`desktop_local_setting`、`settings_owner_source` |
| [desktop_work.py](../../src/fat_fish/gateway/desktop_work.py) | 本机 Worker 启停与健康检查 | `apply`、`snapshot`、`local_running` |
| [management_event.py](../../src/fat_fish/gateway/management_event.py) | 管理请求与回执 | `DesktopSettingEvent`、`settings_reply` |
| [media_ingress.py](../../src/fat_fish/gateway/media_ingress.py) | 进入聊天的媒体 | `UnsupportedMedia`、`prepare_media` |
| [pending_publication_intent.py](../../src/fat_fish/gateway/pending_publication_intent.py) | 待补充的发布请求 | `pending_publication_followup` |
| [platform_gateway.py](../../src/fat_fish/gateway/platform_gateway.py) | 装配网关、注册处理器与资源生命周期 | `PlatformGateway` |
| [publication_attachment.py](../../src/fat_fish/gateway/publication_attachment.py) | 发布所用附件 | `edited_publication_body`、`is_returned_word_preview` |
| [publication_image.py](../../src/fat_fish/gateway/publication_image.py) | 待发布图片 | `RecentPublicationImages`、`ImageObservation`、`publication_vision_provider` |
| [publication_request.py](../../src/fat_fish/gateway/publication_request.py) | 解析发布请求 | `PublicationIntent`、`publication_context`、`generate_publication` |
| [quote_context.py](../../src/fat_fish/gateway/quote_context.py) | 提取被引用的消息 | `PublicationQuote`、`with_neighbors`、`excerpt` |
| [reply_schedule.py](../../src/fat_fish/gateway/reply_schedule.py) | 计算回复安排 | `ReplySchedule` |
| [work_turn.py](../../src/fat_fish/gateway/work_turn.py) | 电脑任务与普通聊天的衔接 | `quoted_work_turn` |

## 命令分派

目录 `src/fat_fish/commands`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [progress.py](../../src/fat_fish/commands/progress.py) | 按模式生成等待提示 | `waiting_messages` |
| [agent_tool.py](../../src/fat_fish/commands/agent_tool.py) | 模型提出的指令及结果 | `ManagementTurn`、`offer_management`、`install_native_tool_boundary` |
| [bili_help.py](../../src/fat_fish/commands/bili_help.py) | B 站帮助菜单 | `bili_help` |
| [bili_schedule.py](../../src/fat_fish/commands/bili_schedule.py) | 解析日程命令 | `expand_schedule`、`local_zone`、`delivery_channel` |
| [command_help.py](../../src/fat_fish/commands/command_help.py) | 逐级帮助与用法 | `platform_help`、`platform_memory_help`、`render_help` |
| [confirmation.py](../../src/fat_fish/commands/confirmation.py) | 确认和撤销待办 | `PendingActions` |
| [contextual_intent.py](../../src/fat_fish/commands/contextual_intent.py) | 结合上下文理解操作 | `classify_scoped_intent` |
| [registry.py](../../src/fat_fish/commands/registry.py) | 注册命令和参数规则 | `CommandRegistry`、`CommandRegistration`、`Command` |

## 权限

目录 `src/fat_fish/permissions`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [service.py](../../src/fat_fish/permissions/service.py) | 账号角色、会话授权与权限复核 | `PermissionService`、`Admission` |

## 群内参与

目录 `src/fat_fish/participation`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [decision_adapter.py](../../src/fat_fish/participation/decision_adapter.py) | 适配群聊参与决策 | `DecisionAdapter` |
| [participation.py](../../src/fat_fish/participation/participation.py) | 群聊应答、冷却与参与判定 | `Participation` |

## 人格与偏好

目录 `src/fat_fish/persona`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [chat_settings.py](../../src/fat_fish/persona/chat_settings.py) | 聊天功能偏好 | `ChatSettings`、`feature_enabled` |
| [persona_reply.py](../../src/fat_fish/persona/persona_reply.py) | 组织人格回复 | `render`、`public_default_voice`、`request_public_text` |
| [persona_settings.py](../../src/fat_fish/persona/persona_settings.py) | 人格选择与设置 | `edit_persona`、`persona_catalog`、`effective_notes` |
| [private_persona.py](../../src/fat_fish/persona/private_persona.py) | 私聊人格处理 | `apply_to_turn`、`apply_affix`、`restore_for_storage` |

## 记忆

目录 `src/fat_fish/memory`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [activity.py](../../src/fat_fish/memory/activity.py) | 记录活动 | `Activity`、`Access`、`Source` |
| [backend.py](../../src/fat_fish/memory/backend.py) | 记忆后端接口 | `MemoryBackend` |
| [content_cards.py](../../src/fat_fish/memory/content_cards.py) | 内容卡片 | `ContentCards` |
| [evidence.py](../../src/fat_fish/memory/evidence.py) | 记忆依据 | `Evidence` |
| [experience.py](../../src/fat_fish/memory/experience.py) | 经历与偏好 | `MemeCadence`、`contains_secret`、`meme_intent` |
| [gateway_runtime.py](../../src/fat_fish/memory/gateway_runtime.py) | 网关接入和后台初始化 | `GatewayMemory` |
| [living_memory_adapter.py](../../src/fat_fish/memory/living_memory_adapter.py) | 连接 LivingMemory 插件 | `LivingMemoryAdapter`、`open_living_memory` |
| [runtime.py](../../src/fat_fish/memory/runtime.py) | 记忆操作的生命周期 | `MemoryRuntime`、`Scope`、`SourceEvent` |

## 提醒

目录 `src/fat_fish/reminders`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [dispatch.py](../../src/fat_fish/reminders/dispatch.py) | 到期投递 | `ReminderDispatch`、`ReminderAccess`、`address` |
| [reminders.py](../../src/fat_fish/reminders/reminders.py) | 提醒业务与记录 | `ReminderStore` |
| [timing.py](../../src/fat_fish/reminders/timing.py) | 计算提醒时间 | `parse_time`、`parse_exact_time`、`parse_natural_schedule` |

## 模型与工具

目录 `src/fat_fish/integrations`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [bili_chat_video.py](../../src/fat_fish/integrations/bili_chat_video.py) | 在聊天中处理 B 站视频 | `focused_video_read`、`read_video_subtitle_part`、`video_overview` |
| [bili_evidence.py](../../src/fat_fish/integrations/bili_evidence.py) | 整理 B 站读取依据 | `BiliEvidence`、`ReadingMetadata`、`VideoPart` |
| [bili_shortlink.py](../../src/fat_fish/integrations/bili_shortlink.py) | 短链接解析 | `expand_bilibili_shortlink` |
| [bilibili_read.py](../../src/fat_fish/integrations/bilibili_read.py) | 读取 B 站目标 | `Article`、`OpusState`、`NoRedirect` |
| [deepseek_chatbot.py](../../src/fat_fish/integrations/deepseek_chatbot.py) | DeepSeek 聊天接入 | `DeepSeekChatBot`、`DeepSeekError`、`application_key` |
| [deepseek_tool_output.py](../../src/fat_fish/integrations/deepseek_tool_output.py) | 处理模型工具返回值 | `ToolText`、`install_deepseek_tool_output`、`clean_assistant_history` |
| [forwards.py](../../src/fat_fish/integrations/forwards.py) | 读取合并转发 | `ForwardReader`、`recover_forward_components`、`install_collector_bridge` |
| [meme_requests.py](../../src/fat_fish/integrations/meme_requests.py) | 表情请求 | `MemeRequestState`、`expose_requested_catalog`、`ensure_requested_selection` |
| [qq_bili_card.py](../../src/fat_fish/integrations/qq_bili_card.py) | 解析 QQ 的 B 站卡片 | `RecentCardReads`、`CardRead`、`card_link` |
| [text_files.py](../../src/fat_fish/integrations/text_files.py) | 文本附件读取 | `upload_attachments`、`install_deepseek_files`、`fetch_bytes` |
| [voice_input.py](../../src/fat_fish/integrations/voice_input.py) | 语音输入 | `transcribe_record` |
| [web_chat.py](../../src/fat_fish/integrations/web_chat.py) | 联网聊天上下文 | `start_web_progress`、`finish_web_progress` |
| [web_search.py](../../src/fat_fish/integrations/web_search.py) | 执行搜索 | `ChatReadingPlan`、`offer_search`、`prepare_chat_reading` |

## 代理工具

目录 `src/fat_fish/agents`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [bili_whale.py](../../src/fat_fish/agents/bili_whale.py) | BiliWhale 接入 | `BiliWhaleObservations`、`verified_text_dynamic`、`comment_result` |
| [codec.py](../../src/fat_fish/agents/codec.py) | 工具请求编解码 | `encode`、`normalize` |
| [output.py](../../src/fat_fish/agents/output.py) | 整理输出 | `OutputAuthorization`、`check_external_output` |
| [registry.py](../../src/fat_fish/agents/registry.py) | 工具注册 | `AgentRegistry`、`Manifest`、`WriteLimits` |

## 后台任务

目录 `src/fat_fish/tasks`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [activity_window.py](../../src/fat_fish/tasks/activity_window.py) | 允许执行的时间段 | `due_slot`、`window`、`validate_window` |
| [bili_engagement.py](../../src/fat_fish/tasks/bili_engagement.py) | B 站互动任务 | `engagement_slice`、`engagement_revisions` |
| [bili_exploration.py](../../src/fat_fish/tasks/bili_exploration.py) | 主动探索 | `explore_slice`、`summarize_or_recommend`、`explore_public_context` |
| [bili_reply_steps.py](../../src/fat_fish/tasks/bili_reply_steps.py) | 分步处理回复 | `collect_context`、`classify_reply` |
| [bili_reply_tasks.py](../../src/fat_fish/tasks/bili_reply_tasks.py) | 生成回复任务 | `account_reply_slice`、`autonomous_reply_slice`、`classify_reply_mention` |
| [daily_summaries.py](../../src/fat_fish/tasks/daily_summaries.py) | 每日总结 | `DailySummaries` |
| [executor.py](../../src/fat_fish/tasks/executor.py) | 执行与恢复任务 | `ReadExecutor`、`ReadSlice` |
| [owner_reads.py](../../src/fat_fish/tasks/owner_reads.py) | 处理主人阅读请求 | `OwnerReadTasks`、`ExplorationAlreadyRead` |
| [queue_schema.py](../../src/fat_fish/tasks/queue_schema.py) | 队列表结构 | `require_queue_layout`、`existing_queue_layout` |
| [recommendations.py](../../src/fat_fish/tasks/recommendations.py) | 推荐与投递 | `ScheduledRecommendations`、`deliver_recommendation`、`recommendation_evidence` |
| [scheduler.py](../../src/fat_fish/tasks/scheduler.py) | 调度任务 | `ReadScheduler` |
| [store.py](../../src/fat_fish/tasks/store.py) | 任务记录和状态转换 | `TaskStore`、`Lease`、`ShareQuotaExceeded` |

## 电脑任务服务端

目录 `src/fat_fish/work`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [__init__.py](../../src/fat_fish/work/__init__.py) | 包入口 | — |
| [approvals.py](../../src/fat_fish/work/approvals.py) | 回答与审批 | `ApprovalPreview`、`respond`、`preview` |
| [artifacts.py](../../src/fat_fish/work/artifacts.py) | 收发产物与临时文件 | `ArtifactReceiver`、`Download`、`prune_completed` |
| [commands.py](../../src/fat_fish/work/commands.py) | 电脑命令解析和分派 | `handle`、`DeferredWorkReceipt`、`describe` |
| [context.py](../../src/fat_fish/work/context.py) | 把已核验的结果提供给聊天 | `ReceivedWorkFile`、`WorkAgentReply`、`WorkFileReply` |
| [screens.py](../../src/fat_fish/work/screens.py) | 窗口截图参数与原图校验 | 运行时 |
| [delivery.py](../../src/fat_fish/work/delivery.py) | 状态、摘要与文件投递 | `DeliveryDeferred`、`deliver_progress`、`resolve` |
| [file_followup.py](../../src/fat_fish/work/file_followup.py) | 从已送达记录核验附件并读取缓存原件 | — |
| [file_observation.py](../../src/fat_fish/work/file_observation.py) | 等待平台文件回执和进度通知 | — |
| [effects.py](../../src/fat_fish/work/effects.py) | 彩蛋开关、参数和主题文字 | `EffectPreparationError`、`EffectDisabledError`、`validate` |
| [overwrite.py](../../src/fat_fish/work/overwrite.py) | 文件覆盖预览与确认 | `decide_overwrite`、`replacement`、`preview_overwrite` |
| [patches.py](../../src/fat_fish/work/patches.py) | 补丁预览及应用确认 | `verified_patch`、`decide_patch`、`preview_patch` |
| [presentation.py](../../src/fat_fish/work/presentation.py) | 展示结果与错误翻译 | `edit_summary_text`、`approval_action_text`、`failure_text` |
| [project_intent.py](../../src/fat_fish/work/project_intent.py) | 项目名和搜索条件 | `project_search`、`workspace_alias` |
| [protocol.py](../../src/fat_fish/work/protocol.py) | 帧和动作校验 | `decode`、`encode`、`uuid_text` |
| [recovery.py](../../src/fat_fish/work/recovery.py) | 重连后查询任务与缺失文件 | `Reconciliation` |
| [retry.py](../../src/fat_fish/work/retry.py) | 按引用重试未启动的会话 | `retry_failure`、`explicit_retry` |
| [security.py](../../src/fat_fish/work/security.py) | 请求者身份与授权 | `Requester`、`authorize`、`verify_group_member` |
| [service.py](../../src/fat_fish/work/service.py) | 提交、续期与投递协调 | `WorkService`、`Origin`、`ArtifactUpload` |
| [session_router.py](../../src/fat_fish/work/session_router.py) | 选择会话或引用历史结果 | `SessionChoiceError`、`choose_session` |
| [store.py](../../src/fat_fish/work/store.py) | 任务账本与待投递表 | `WorkStore` |
| [task_numbers.py](../../src/fat_fish/work/task_numbers.py) | 将任务短号解析为当前账号与会话中的唯一任务，重号时给出可区分的前缀 | `short_id`、`resolve_number`、`choose_number` |
| [transport.py](../../src/fat_fish/work/transport.py) | 加密连接和设备消息 | `WorkTransport`、`Link` |

## 外部平台与受控执行

目录 `src/fat_fish/external_platform`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [authorization_expiry.py](../../src/fat_fish/external_platform/authorization_expiry.py) | 授权有效期 | `parse_expiry`、`format_expiry` |
| [automatic_comment_claims.py](../../src/fat_fish/external_platform/automatic_comment_claims.py) | 自动评论去重 | `import_prior_claims`、`claim_top_level` |
| [autonomous_comments.py](../../src/fat_fish/external_platform/autonomous_comments.py) | 自动评论决策 | `AutonomousComments`、`public_video_commentable` |
| [autonomous_favorites.py](../../src/fat_fish/external_platform/autonomous_favorites.py) | 自动收藏决策 | `AutonomousFavorites` |
| [autonomous_likes.py](../../src/fat_fish/external_platform/autonomous_likes.py) | 自动点赞决策 | `AutonomousLikes` |
| [bili_access.py](../../src/fat_fish/external_platform/bili_access.py) | B 站访问控制 | `BiliAccessStore`、`BiliRole`、`BiliPeerIdentity` |
| [bili_read_access.py](../../src/fat_fish/external_platform/bili_read_access.py) | 核验读取账号、登录状态与匿名降级条件 | — |
| [bili_discovery_access.mjs](../../src/fat_fish/external_platform/bili_discovery_access.mjs) | 搜索与发现的访问范围 | — |
| [bili_video_access.mjs](../../src/fat_fish/external_platform/bili_video_access.mjs) | 视频与媒体读取账号校验 | — |
| [bili_public_page.mjs](../../src/fat_fish/external_platform/bili_public_page.mjs) | 公开页面的登录态读取与地址限制 | — |
| [bili_audio_transcription.py](../../src/fat_fish/external_platform/bili_audio_transcription.py) | 音频转写 | `transcribe_public_video`、`audio_transcription_configured` |
| [bili_card_evidence.py](../../src/fat_fish/external_platform/bili_card_evidence.py) | 卡片提供的内容依据 | `evidence_versions`、`card_provenance`、`preferred_card_provenance` |
| [bili_comment_post.mjs](../../src/fat_fish/external_platform/bili_comment_post.mjs) | 提交评论的平台调用 | `ToolExit` |
| [bili_comment_post.py](../../src/fat_fish/external_platform/bili_comment_post.py) | 评论提交参数与结果 | `WhaleCommentPublisher`、`CommentIntent`、`public_comment_point` |
| [bili_comment_receipt.mjs](../../src/fat_fish/external_platform/bili_comment_receipt.mjs) | 读取评论回执 | `read`、`recordName` |
| [bili_communication.py](../../src/fat_fish/external_platform/bili_communication.py) | B 站消息适配 | `BiliInboxProvider`、`create_provider` |
| [bili_creator_activity.mjs](../../src/fat_fish/external_platform/bili_creator_activity.mjs) | 获取创作者活动 | `requestFailure`、`projectActivity` |
| [bili_creator_activity.py](../../src/fat_fish/external_platform/bili_creator_activity.py) | 整理创作者活动 | `read_creator_activity`、`format_creator_activity`、`creator_space_uid` |
| [bili_dm_history.mjs](../../src/fat_fish/external_platform/bili_dm_history.mjs) | 读取私信历史 | `load` |
| [bili_dm_reply.mjs](../../src/fat_fish/external_platform/bili_dm_reply.mjs) | 发送私信 | `device` |
| [bili_dm_reply.py](../../src/fat_fish/external_platform/bili_dm_reply.py) | 组织私信回复 | `WhalePrivatePublisher`、`whale_private_send_delay` |
| [bili_dynamic_comments.mjs](../../src/fat_fish/external_platform/bili_dynamic_comments.mjs) | 读取动态评论 | — |
| [bili_dynamic_detail.mjs](../../src/fat_fish/external_platform/bili_dynamic_detail.mjs) | 读取动态原文 | — |
| [bili_dynamic_detail.py](../../src/fat_fish/external_platform/bili_dynamic_detail.py) | 整理动态详情 | `WhalePublicDynamicReader` |
| [bili_dynamic_like.mjs](../../src/fat_fish/external_platform/bili_dynamic_like.mjs) | 提交动态点赞 | — |
| [bili_dynamic_post.mjs](../../src/fat_fish/external_platform/bili_dynamic_post.mjs) | 发布动态的平台调用 | `authorize`、`approvedImageReference`、`ToolExit` |
| [bili_dynamic_post.py](../../src/fat_fish/external_platform/bili_dynamic_post.py) | 组织动态发布 | `WhaleTextPublisher`、`DynamicCsrfRejected`、`public_write_gap_seconds` |
| [bili_dynamic_revision.mjs](../../src/fat_fish/external_platform/bili_dynamic_revision.mjs) | 修改和删除动态 | `profile`、`allowedWrite`、`approvedOriginal` |
| [bili_favorite_post.mjs](../../src/fat_fish/external_platform/bili_favorite_post.mjs) | 提交收藏操作 | `UpstreamExit` |
| [bili_favorite_scope.mjs](../../src/fat_fish/external_platform/bili_favorite_scope.mjs) | 核对收藏夹范围 | `favoriteScope` |
| [bili_favorite_state.mjs](../../src/fat_fish/external_platform/bili_favorite_state.mjs) | 读取收藏状态 | — |
| [bili_favorite_state.py](../../src/fat_fish/external_platform/bili_favorite_state.py) | 核验收藏结果 | `read_favorite_state` |
| [bili_feed.mjs](../../src/fat_fish/external_platform/bili_feed.mjs) | 读取关注流 | — |
| [bili_headless_account.mjs](../../src/fat_fish/external_platform/bili_headless_account.mjs) | 读取后台账号信息 | `boundAccount` |
| [bili_inbox.py](../../src/fat_fish/external_platform/bili_inbox.py) | 处理 B 站收件箱 | `BiliInbox` |
| [bili_like_operation.mjs](../../src/fat_fish/external_platform/bili_like_operation.mjs) | 点赞平台调用 | `runLikeOperation` |
| [bili_media.py](../../src/fat_fish/external_platform/bili_media.py) | 媒体处理入口 | `MediaSandboxUnavailable`、`make_storyboard`、`read_video_screenshot` |
| [bili_media_download.mjs](../../src/fat_fish/external_platform/bili_media_download.mjs) | 下载媒体 | `safeMediaURL`、`mediaStream` |
| [bili_media_windows.py](../../src/fat_fish/external_platform/bili_media_windows.py) | Windows 媒体处理 | `decode`、`read_task_budget`、`configuration` |
| [bili_mention_name.mjs](../../src/fat_fish/external_platform/bili_mention_name.mjs) | 解析被提及的名字 | — |
| [bili_plain_text.py](../../src/fat_fish/external_platform/bili_plain_text.py) | 提取可展示正文 | `bili_plain_text`、`bili_join_chat_lines` |
| [bili_poller.py](../../src/fat_fish/external_platform/bili_poller.py) | 轮询消息 | `BiliDmService`、`WhalePrivateReader`、`BiliPrivatePoller` |
| [bili_public_media.py](../../src/fat_fish/external_platform/bili_public_media.py) | 公开媒体读取 | `PublicMediaUnavailable`、`capture_public_media`、`public_media_reference` |
| [bili_public_text.py](../../src/fat_fish/external_platform/bili_public_text.py) | 公开文字筛选 | `BiliPublicText`、`ChatCoreBiliPublicText`、`recommendation_introduction` |
| [bili_public_video.mjs](../../src/fat_fish/external_platform/bili_public_video.mjs) | 读取公开视频 | `PublicMediaError`、`signedObject`、`signedMirror` |
| [bili_public_video_extra.mjs](../../src/fat_fish/external_platform/bili_public_video_extra.mjs) | 视频附加信息 | `bounded`、`extra` |
| [bili_public_video_metadata.mjs](../../src/fat_fish/external_platform/bili_public_video_metadata.mjs) | 视频元数据 | — |
| [bili_public_video_subtitles.mjs](../../src/fat_fish/external_platform/bili_public_video_subtitles.mjs) | 读取字幕目录 | `readTrack`、`download` |
| [bili_related_videos.mjs](../../src/fat_fish/external_platform/bili_related_videos.mjs) | 关联视频 | — |
| [bili_reply_candidates.py](../../src/fat_fish/external_platform/bili_reply_candidates.py) | 回复候选筛选 | `read_reply_context`、`reply_context_current`、`read_mention_context` |
| [bili_reply_notifications.mjs](../../src/fat_fish/external_platform/bili_reply_notifications.mjs) | 读取回复通知 | — |
| [bili_search.mjs](../../src/fat_fish/external_platform/bili_search.mjs) | 执行平台搜索 | `classify`、`search` |
| [bili_search.py](../../src/fat_fish/external_platform/bili_search.py) | 解析搜索结果 | `discover_videos`、`search_videos`、`format_video_candidates` |
| [bili_subtitle_part.mjs](../../src/fat_fish/external_platform/bili_subtitle_part.mjs) | 读取指定分段字幕 | `fail`、`checkReply`、`trackUrl` |
| [bili_thread_page.mjs](../../src/fat_fish/external_platform/bili_thread_page.mjs) | 读取讨论串分页 | — |
| [bili_video_evidence.mjs](../../src/fat_fish/external_platform/bili_video_evidence.mjs) | 读取视频依据 | — |
| [bili_video_frames.mjs](../../src/fat_fish/external_platform/bili_video_frames.mjs) | 提取视频帧 | `run` |
| [bili_video_like.mjs](../../src/fat_fish/external_platform/bili_video_like.mjs) | 视频点赞 | — |
| [bili_video_scope.mjs](../../src/fat_fish/external_platform/bili_video_scope.mjs) | 约束视频读取范围 | `readObject`、`verifyVideo` |
| [bili_video_vision.py](../../src/fat_fish/external_platform/bili_video_vision.py) | 分析视频画面 | `analyze_public_video`、`vision_config` |
| [bili_write_alarms.py](../../src/fat_fish/external_platform/bili_write_alarms.py) | 写入异常告警 | `BiliWriteAlarms`、`OwnerAlarm`、`deliver_owner_alarm` |
| [comment_publication.py](../../src/fat_fish/external_platform/comment_publication.py) | 发布评论和回复 | `CommentPublication`、`comment_document` |
| [comment_receipts.py](../../src/fat_fish/external_platform/comment_receipts.py) | 核对评论送达 | `comment_matches` |
| [dsh_bili_settings.py](../../src/fat_fish/external_platform/dsh_bili_settings.py) | 解析设置页请求与写入回执 | `BiliSettingsMailbox`、`SettingsRequest`、`desktop_values` |
| [dsh_evidence.py](../../src/fat_fish/external_platform/dsh_evidence.py) | 准备 DSH 可读内容 | `DshEvidenceSummarizer`、`CandidateChoice`、`CandidateBatchChoice` |
| [dsh_evidence_broker.py](../../src/fat_fish/external_platform/dsh_evidence_broker.py) | 代理 DSH 依据请求 | `ScopedEvidence`、`write_tool_overlay` |
| [dsh_evidence_relay.py](../../src/fat_fish/external_platform/dsh_evidence_relay.py) | 中转只读资料 | `serve`、`read_evidence`、`reply` |
| [dsh_launcher.py](../../src/fat_fish/external_platform/dsh_launcher.py) | 启动 DSH | `DshLauncher`、`configured_dsh` |
| [dsh_model_broker.py](../../src/fat_fish/external_platform/dsh_model_broker.py) | 代理模型请求 | `ModelBroker`、`model_payload` |
| [dsh_readonly.patch.yml](../../src/fat_fish/external_platform/dsh_readonly.patch.yml) | 只读工具预设 | — |
| [dsh_runtime_profile.py](../../src/fat_fish/external_platform/dsh_runtime_profile.py) | 运行配置与版本 | `profile_settings` |
| [dsh_sessions.py](../../src/fat_fish/external_platform/dsh_sessions.py) | 派生独立会话标识 | `ReadTurnReceipt`、`DshReadSessions`、`SessionScope` |
| [dsh_stdio.py](../../src/fat_fish/external_platform/dsh_stdio.py) | 标准输入输出传输 | `DshStdio`、`DshRpcError`、`DshProtocolError` |
| [dsh_windows.py](../../src/fat_fish/external_platform/dsh_windows.py) | Windows 启动适配 | `DshWindowsLauncher` |
| [dsh_windows_bridge.cjs](../../src/fat_fish/external_platform/dsh_windows_bridge.cjs) | Windows 端桥接 | — |
| [dsh_wsl.py](../../src/fat_fish/external_platform/dsh_wsl.py) | WSL 调用入口 | `DshWslLauncher`、`DshWslTiming`、`stop_guest` |
| [dsh_wsl_worker.py](../../src/fat_fish/external_platform/dsh_wsl_worker.py) | WSL 内任务执行 | `_control`、`_run`、`_wait_system_bus` |
| [dynamic_revision.py](../../src/fat_fish/external_platform/dynamic_revision.py) | 修改和删除已发布动态 | `DynamicRevision`、`DynamicRevisionStatus`、`public_text_snapshot` |
| [gateway.py](../../src/fat_fish/external_platform/gateway.py) | 协调外部平台请求 | `ReadGateway`、`ReadCondition`、`ReadRequest` |
| [image_publication.py](../../src/fat_fish/external_platform/image_publication.py) | 图片发布 | `ImagePublication`、`public_image_snapshot`、`prepare_publication_image` |
| [interaction_settings.py](../../src/fat_fish/external_platform/interaction_settings.py) | 互动范围与偏好 | `InteractionSettings`、`valid_reply_quota` |
| [linux_tool_group.py](../../src/fat_fish/external_platform/linux_tool_group.py) | Linux 工具资源组 | `LinuxToolGroup` |
| [policy.py](../../src/fat_fish/external_platform/policy.py) | 外部操作策略 | `InteractionPolicy`、`Admission`、`Destination` |
| [process_fence.py](../../src/fat_fish/external_platform/process_fence.py) | 约束子进程范围 | `prior_stopped`、`worker_identity`、`track_processes` |
| [process_priority.py](../../src/fat_fish/external_platform/process_priority.py) | 子进程优先级 | `ProcessCleanupUnconfirmed`、`background_argv` |
| [publication.py](../../src/fat_fish/external_platform/publication.py) | 发布操作与授权 | `PublicationStore`、`UnreconciledDynamicRevision` |
| [publication_preview.py](../../src/fat_fish/external_platform/publication_preview.py) | 生成发布预览 | `render_publication_preview` |
| [publication_word.py](../../src/fat_fish/external_platform/publication_word.py) | 读取 Word 供发布 | `WordPublicationBody`、`read_publication_word_body` |
| [share.py](../../src/fat_fish/external_platform/share.py) | 分享处理 | `ShareDispatch`、`scheduled_mention_description` |
| [text_publication.py](../../src/fat_fish/external_platform/text_publication.py) | 纯文本发布 | `TextPublication` |
| [tool_scratch.py](../../src/fat_fish/external_platform/tool_scratch.py) | 临时工作目录 | `tool_scratch` |
| [video_interaction_publication.py](../../src/fat_fish/external_platform/video_interaction_publication.py) | 视频互动提交 | `VideoInteractionPublication`、`WhaleVideoInteractionPublisher`、`WhaleLikePublisher` |
| [windows_appcontainer.py](../../src/fat_fish/external_platform/windows_appcontainer.py) | Windows 应用容器隔离 | `AppContainer`、`SandboxProcess` |
| [windows_job.py](../../src/fat_fish/external_platform/windows_job.py) | Windows 作业对象 | `WindowsJob` |

## 管理与安装

目录 `fat_fish_management`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [__init__.py](../../fat_fish_management/__init__.py) | 包入口 | — |
| [audit_release.py](../../fat_fish_management/audit_release.py) | 审核发布目录 | `audit` |
| [authenticated_health.py](../../fat_fish_management/authenticated_health.py) | 已认证健康检查 | — |
| [bilibili_media.py](../../fat_fish_management/bilibili_media.py) | 配置 B 站媒体工具 | `windows_media_environment` |
| [components.py](../../fat_fish_management/components.py) | 安装组件选择 | `llbot_status`、`lifecycle`、`communication_health` |
| [configure_chat.py](../../fat_fish_management/configure_chat.py) | 聊天服务配置 | `configure` |
| [configure_experience.py](../../fat_fish_management/configure_experience.py) | 经历与偏好配置 | `configure`、`native_pack_modules` |
| [configure_local_models.py](../../fat_fish_management/configure_local_models.py) | 本地模型配置 | — |
| [configure_onebot.py](../../fat_fish_management/configure_onebot.py) | OneBot 配置向导 | `configure` |
| [connection_health.py](../../fat_fish_management/connection_health.py) | 连接状态判定 | `read_connection` |
| [controller.py](../../fat_fish_management/controller.py) | 管理动作分派 | `main`、`Parser`、`install` |
| [dashboard_login.py](../../fat_fish_management/dashboard_login.py) | 管理页登录 | `DashboardTwoFactorRequired`、`DashboardLoginRequired`、`authenticate` |
| [data_integrity.py](../../fat_fish_management/data_integrity.py) | 实例数据检查 | `sqlite_checks`、`validate` |
| [dependencies.py](../../fat_fish_management/dependencies.py) | 解析和安装依赖 | `OfficialReleaseRedirect`、`acquire`、`build_release` |
| [desktop_maintenance.py](../../fat_fish_management/desktop_maintenance.py) | 模型、分段、备份、验证和发行切换 | `status`、`apply` |
| [bili_account.py](../../fat_fish_management/bili_account.py) | 机器人账号扫码、实名核验和手动功能检查 | `handle`、`run` |
| [desktop_controls.py](../../fat_fish_management/desktop_controls.py) | 桌面控制请求 | `main`、`LLBotStartupError`、`ensure_llbot` |
| [desktop_platforms.py](../../fat_fish_management/desktop_platforms.py) | 选择启动平台 | `publish_json`、`save_selection`、`startup_environment` |
| [doctor.py](../../fat_fish_management/doctor.py) | 诊断实例 | — |
| [dsh_windows_setup.py](../../fat_fish_management/dsh_windows_setup.py) | 准备 Windows DSH | `main`、`register_windows_runtime` |
| [errors.py](../../fat_fish_management/errors.py) | 管理错误 | `Fault` |
| [external_restore.py](../../fat_fish_management/external_restore.py) | 恢复外部任务 | `suspend_external_authority`、`external_scratch` |
| [install_progress.py](../../fat_fish_management/install_progress.py) | 显示安装进度 | `progress` |
| [instance.py](../../fat_fish_management/instance.py) | 实例目录和发布校验 | `restore`、`initialize`、`copy_plugin_resources` |
| [lifecycle_lock.py](../../fat_fish_management/lifecycle_lock.py) | 串行化启动与维护 | `file_lock`、`exclusive` |
| [linux_install.py](../../fat_fish_management/linux_install.py) | 安装 Linux 服务 | `main` |
| [linux_run.py](../../fat_fish_management/linux_run.py) | 启动 Linux 服务 | `main`、`configure_tool_budget` |
| [local_model_ports.py](../../fat_fish_management/local_model_ports.py) | 分配本地模型端口 | `repair_port` |
| [manage.py](../../fat_fish_management/manage.py) | 版本激活与进程控制 | `start`、`activate`、`recover_upgrade` |
| [memory_cutover.py](../../fat_fish_management/memory_cutover.py) | 切换记忆存储 | `complete_memory_cutover`、`discard_retired_memory`、`configure_plugin` |
| [migration.py](../../fat_fish_management/migration.py) | 迁移实例内容 | `export`、`relocate_configuration`、`validate_snapshot` |
| [migration_cli.py](../../fat_fish_management/migration_cli.py) | 换机命令入口 | — |
| [migration_package.py](../../fat_fish_management/migration_package.py) | 打包与校验迁移数据 | `unpack`、`pack`、`portable_name` |
| [onebot_config.py](../../fat_fish_management/onebot_config.py) | 读写 OneBot 配置 | `listener` |
| [queue_upgrade.py](../../fat_fish_management/queue_upgrade.py) | 队列升级 | `convert_task_database` |
| [rollback_optional_dependencies.py](../../fat_fish_management/rollback_optional_dependencies.py) | 撤销可选依赖 | — |
| [run_chat.py](../../fat_fish_management/run_chat.py) | 启动聊天进程 | `main`、`run_instance` |
| [seed_persona.py](../../fat_fish_management/seed_persona.py) | 初始化人格 | `main` |
| [service_health.py](../../fat_fish_management/service_health.py) | 服务健康状态 | `probe` |
| [setup_work.py](../../fat_fish_management/setup_work.py) | 电脑配对与凭据轮换 | `main`、`issue_invitation`、`provision` |
| [llbot.py](../../fat_fish_management/llbot.py) | 双端连接配置 | `direct_environment`、`check_install` |
| [llbot_runtime.py](../../fat_fish_management/llbot_runtime.py) | Windows 组件管理 | `acquire_release`、`launch` |
| [windows.py](../../fat_fish_management/windows.py) | Windows 管理实现 | `running_process_creation`、`run_script`、`environment_checks` |

## 构建脚本

目录 `scripts/build`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Assert-Build-Writers.ps1](../../scripts/build/Assert-Build-Writers.ps1) | 检查构建写入方 | — |
| [Bootstrap-Python.ps1](../../scripts/build/Bootstrap-Python.ps1) | 准备 Python | `InstallPinnedSQLite` |
| [Install-Runtime.ps1](../../scripts/build/Install-Runtime.ps1) | 安装运行环境 | — |
| [Receive-Download.ps1](../../scripts/build/Receive-Download.ps1) | 获取发行资产 | `OpenDownloadResponse`、`ReceiveDownload` |
| [Test-ManagedPython.ps1](../../scripts/build/Test-ManagedPython.ps1) | 检查受管解释器 | `Test-FfaPython` |

## 桌面入口

目录 `scripts/desktop`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Enable-Full-Dependencies.ps1](../../scripts/desktop/Enable-Full-Dependencies.ps1) | 切换完整依赖 | — |
| [Initialize-DesktopInteraction.ps1](../../scripts/desktop/Initialize-DesktopInteraction.ps1) | 初始化桌面交互 | `ReadClipboardText`、`ReadConsoleKey`、`CheckCancel` |
| [Invoke-Desktop.ps1](../../scripts/desktop/Invoke-Desktop.ps1) | 执行桌面命令 | `ShowProgress`、`RunJson`、`ManagedPython` |
| [Invoke-ManagedProcess.ps1](../../scripts/desktop/Invoke-ManagedProcess.ps1) | 运行受管进程 | `Protect-FfaWindowsArgument`、`Invoke-FfaManagedProcess` |

## 环境检查

目录 `scripts/diagnostics`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Check-Environment.ps1](../../scripts/diagnostics/Check-Environment.ps1) | 检查系统依赖 | — |

## 进程与目录

目录 `scripts/process`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Import-NativeProcess.ps1](../../scripts/process/Import-NativeProcess.ps1) | 原生进程接口 | `Get-NativeProcessInfo` |
| [Import-ProcessIdentity.ps1](../../scripts/process/Import-ProcessIdentity.ps1) | 核验进程身份 | `Read-ManagedJson`、`Stop-VerifiedProcess` |
| [Protect-Private.ps1](../../scripts/process/Protect-Private.ps1) | 设置私有目录权限 | — |

## 本地模型

目录 `scripts/services`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Invoke-LocalModels.ps1](../../scripts/services/Invoke-LocalModels.ps1) | 本地向量模型服务启停 | — |

## Windows 任务执行

目录 `worker/windows-worker/src/fat_fish_worker`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [__init__.py](../../worker/windows-worker/src/fat_fish_worker/__init__.py) | 包入口 | — |
| [__main__.py](../../worker/windows-worker/src/fat_fish_worker/__main__.py) | 命令行入口及本地控制 | `main`、`instance_lock`、`device_token` |
| [artifacts.py](../../worker/windows-worker/src/fat_fish_worker/artifacts.py) | 保存和清理传输文件 | `Artifacts`、`filename`、`valid_id` |
| [connection.py](../../worker/windows-worker/src/fat_fish_worker/connection.py) | 远端配对、隧道和回环端点选择 | `request`、`complete`、`tunnel` |
| [desktop.py](../../worker/windows-worker/src/fat_fish_worker/desktop.py) | 工作端生命周期与本机设置管道 | `run_device`、`view`、`change` |
| [settings.ps1](../../worker/windows-worker/src/fat_fish_worker/settings.ps1) | Windows 设置和托盘交互 | `Update-WorkView` |
| [features.py](../../worker/windows-worker/src/fat_fish_worker/features.py) | 功能可用性、同步与执行校验 | `snapshot`、`configure`、`allowed` |
| [client.py](../../worker/windows-worker/src/fat_fish_worker/client.py) | 连接、收发与重放 | `Client`、`unique_object`、`reject_constant` |
| [codex.py](../../worker/windows-worker/src/fat_fish_worker/codex.py) | Codex 可执行文件、代理与运行环境 | `CodexEvents`、`run_codex`、`codex_proxy_environment` |
| [codex_app_server.py](../../worker/windows-worker/src/fat_fish_worker/codex_app_server.py) | 处理 Codex 原生会话和异步提问 | `AppServer`、`open_server` |
| [official_cua.py](../../worker/windows-worker/src/fat_fish_worker/official_cua.py) | DeepSeek Harness 官方 cua-mcp 会话与授权转发。桌面交接时先解析状态根目录的真实路径，再校验固定的 Computer Use 子目录，避免 Windows 短路径误拒绝或目录重定向越界 | 运行时 |
| [device.py](../../worker/windows-worker/src/fat_fish_worker/device.py) | 检查桌面与截图 | `capture`、`monitors`、`inspect_foreground` |
| [document_text.py](../../worker/windows-worker/src/fat_fish_worker/document_text.py) | 提取 Office、PDF 和日志正文 | `extract` |
| [dsh.py](../../worker/windows-worker/src/fat_fish_worker/dsh.py) | DSH 任务与会话 | `DshSession`、`ModelRelay`、`run_dsh` |
| [dsh_model_bridge.cjs](../../worker/windows-worker/src/fat_fish_worker/dsh_model_bridge.cjs) | DSH 模型桥接 | — |
| [dsh_readonly.yml](../../worker/windows-worker/src/fat_fish_worker/dsh_readonly.yml) | 只读预设 | — |
| [effects.py](../../worker/windows-worker/src/fat_fish_worker/effects.py) | 播放彩蛋 | `Overlay`、`parameters`、`notification_block` |
| [engines.py](../../worker/windows-worker/src/fat_fish_worker/engines.py) | 引擎选择与授权 | `Engines`、`EngineResult`、`EngineError` |
| [files.py](../../worker/windows-worker/src/fat_fish_worker/files.py) | 文件收发与路径核验 | `put`、`find`、`locked_parent` |
| [handoff.py](../../worker/windows-worker/src/fat_fish_worker/handoff.py) | 把会话交给桌面应用 | `run_desktop_dsh`、`desktop_host`、`read_desktop_token` |
| [local_status.py](../../worker/windows-worker/src/fat_fish_worker/local_status.py) | 本机中文状态 | `main`、`LocalArgumentParser`、`history` |
| [native_popup.ps1](../../worker/windows-worker/src/fat_fish_worker/native_popup.ps1) | 原生按钮弹窗 | — |
| [overlay.ps1](../../worker/windows-worker/src/fat_fish_worker/overlay.ps1) | 动画、弹幕和文字绘制 | — |
| [pairing.py](../../worker/windows-worker/src/fat_fish_worker/pairing.py) | 读取配对邀请 | `redeem`、`unprotect` |
| [policy.py](../../worker/windows-worker/src/fat_fish_worker/policy.py) | 本机能力与限制 | `WorkError`、`rooted`、`authorize` |
| [project_search.py](../../worker/windows-worker/src/fat_fish_worker/project_search.py) | 定位项目和匹配文件 | `lookup` |
| [project_tools.py](../../worker/windows-worker/src/fat_fish_worker/project_tools.py) | 为引擎提供项目工具 | `ProjectTools` |
| [projects.py](../../worker/windows-worker/src/fat_fish_worker/projects.py) | 共享目录登记和默认只读范围 | `read_scope`、`remember`、`remembered_directory` |
| [retention.py](../../worker/windows-worker/src/fat_fish_worker/retention.py) | 核对和清理过期报告 | `inventory` |
| [runtime.py](../../worker/windows-worker/src/fat_fish_worker/runtime.py) | 任务并发、询问与取消 | `Runtime`、`Context` |
| [scripts.py](../../worker/windows-worker/src/fat_fish_worker/scripts.py) | 执行已授权版本的脚本 | `process_stream`、`run_script`、`run_process` |
| [search_agent.py](../../worker/windows-worker/src/fat_fish_worker/search_agent.py) | DSH 多轮只读补搜 | `SearchTools`、`explore` |
| [search_catalog.py](../../worker/windows-worker/src/fat_fish_worker/search_catalog.py) | 按位置、类型、日期筛选和检索正文 | `Catalog`、`Entry`、`walk` |
| [search_tools.py](../../worker/windows-worker/src/fat_fish_worker/search_tools.py) | 调用 fd 和 ripgrep | `fd_walk`、`rg_files` |
| [store.py](../../worker/windows-worker/src/fat_fish_worker/store.py) | 任务、事件及原生会话记录 | `Store` |
| [win_transaction.py](../../worker/windows-worker/src/fat_fish_worker/win_transaction.py) | Windows 事务覆盖 | `overwrite_transaction` |
| [window_capture.py](../../worker/windows-worker/src/fat_fish_worker/window_capture.py) | 独立进程抓取窗口 | `capture`、`render` |
| [workspace_edit.py](../../worker/windows-worker/src/fat_fish_worker/workspace_edit.py) | 在隔离副本编辑与应用补丁 | `run_isolated_edit` |
| [workspaces.py](../../worker/windows-worker/src/fat_fish_worker/workspaces.py) | 管理工作区与副本 | `apply`、`registered_workspace`、`git_environment` |

## Worker 发行脚本

目录 `worker/windows-worker/scripts`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [Build-Worker.ps1](../../worker/windows-worker/scripts/Build-Worker.ps1) | 构建离线安装包 | — |
| [Install-Worker.ps1](../../worker/windows-worker/scripts/Install-Worker.ps1) | 安装独立环境 | — |
| [Start-Worker.ps1](../../worker/windows-worker/scripts/Start-Worker.ps1) | 启动后台或前台进程 | `Stop-WorkerStartup`、`Test-WorkerRunning`、`Quote-WorkerArgument` |
| [Uninstall-Worker.ps1](../../worker/windows-worker/scripts/Uninstall-Worker.ps1) | 卸载指定程序 | — |
| [Upgrade-Worker.ps1](../../worker/windows-worker/scripts/Upgrade-Worker.ps1) | 并排升级 | — |
| [Worker.ps1](../../worker/windows-worker/scripts/Worker.ps1) | 转发本机命令 | — |
| [stage_search.py](../../worker/windows-worker/scripts/stage_search.py) | 核验并暂存离线搜索依赖 | `stage` |

## DSH 桌面桥

目录 `worker/windows-worker/dsh-plugin`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [cordis.patch.yml](../../worker/windows-worker/dsh-plugin/cordis.patch.yml) | 声明桌面插件装配 | — |
| [restricted.mjs](../../worker/windows-worker/dsh-plugin/restricted.mjs) | 限定桌面会话可用工具 | `bindEdit`、`scopedTurn`、`parse` |
| [server.mjs](../../worker/windows-worker/dsh-plugin/server.mjs) | 转发任务并同步会话 | `visible`、`questions`、`inputAnswer` |

## 桌面设置插件

目录 `examples/dsh/ffa-bilibili-settings` 和 `panel`。参见[管理面板与宿主接口](MANAGEMENT_RUNTIME.md#管理面板与宿主接口)。

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [client.js](../../examples/dsh/ffa-bilibili-settings/client.js) | 桌面及独立面板共用的设置界面 | `Settings` |
| [server.mjs](../../panel/server.mjs) | 独立面板、登录、回执与服务控制 | `panel`、`unitArgs` |
| [access.mjs](../../panel/access.mjs) | 核心登录桥、分级访问与 HTTPS 监听 | `panelCall`、`publicAccess`、`scopedRequest` |
| [security.mjs](../../panel/security.mjs) | 设备、记录、登录策略和证书配置 | `security` |
| [console.mjs](../../panel/console.mjs) | 本机控制台跳转与插件资源代理 | `pluginAsset`、`rememberView` |
| [panel_cert.py](../../Linux/panel_cert.py) | Linux 证书申请、续期与发布 | `command`、`publish` |
| [boot.js](../../panel/boot.js) | 浏览器启动与请求适配 | `fishPanel` |
| [actions.json](../../panel/actions.json) | 核心设置动作与参数个数 | `_SECTIONS` |
| [cordis.patch.yml](../../examples/dsh/ffa-bilibili-settings/cordis.patch.yml) | 声明设置插件装配 | — |
| [bili-account.mjs](../../examples/dsh/ffa-bilibili-settings/bili-account.mjs) | 扫码会话和手动检查限频 | `createBiliAccount` |
| [server.mjs](../../examples/dsh/ffa-bilibili-settings/server.mjs) | 本机请求、状态与健康检查 | `localDirectory`、`browserRequestAllowed`、`readSafe` |

## 诊断程序

目录 `diagnostics`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [backup_claim_ledger.py](../../diagnostics/backup_claim_ledger.py) | 备份领取账本 | `backup` |
| [measure_sqlite_claim.py](../../diagnostics/measure_sqlite_claim.py) | 比较领取操作耗时 | `measure`、`distribution` |

## 消息耗时探针

目录 `diagnostics/latency_probe`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [client.py](../../diagnostics/latency_probe/client.py) | 发起探测 | `main`、`window`、`show` |
| [launch.py](../../diagnostics/latency_probe/launch.py) | 启动诊断进程 | `main` |
| [probe.py](../../diagnostics/latency_probe/probe.py) | 记录处理阶段耗时 | `Trace`、`Writer`、`Span` |

## 包与模型配置

目录 `src/fat_fish`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [__init__.py](../../src/fat_fish/__init__.py) | 包入口 | — |
| [model_config.py](../../src/fat_fish/model_config.py) | 聊天模型配置 | — |

## 市场插件与原生接口

[核心入口](../../plugins/fat_fish_core/main.py)统一登记下文的转发、权限、健康和提醒服务。各服务可分开维护，发布时随核心一起装配。市场包使用独立的[安装和审核流程](MARKET.md)。

| 场景 | 源码入口 | 回归 |
| --- | --- | --- |
| 安装、升级、卸载与续装 | [事务](../../fat_fish_management/plugin_transaction.py) · [暂存与自动审核](../../fat_fish_management/plugin_autoreview.py) · [续装](../../fat_fish_management/plugin_resume.py) | [安装事务](../../tests/test_market_transaction.py) · [恢复](../../tests/test_plugin_resume.py) |
| 兼容判定与严重冲突复现 | [包检查](../../fat_fish_management/plugin_compatibility.py) · [影响](../../fat_fish_management/plugin_effects.py) · [消息回放](../../fat_fish_management/plugin_conflict_probe.py) | [宿主影响](../../tests/test_market_host_effects.py) · [安装决策](../../tests/test_market_decision.py) |
| 审核页操作、反馈和轻量调整 | [审核](../../fat_fish_management/plugin_review.py) · [问题反馈](../../fat_fish_management/plugin_feedback.py) · [方案选择](../../fat_fish_management/plugin_adapter_plan.py) | [审核](../../tests/test_plugin_review.py) · [桌面操作](../../tests/desktop_work.test.mjs) |
| 命令、会话交互与工具授权 | [事件授权](../../src/fat_fish/permissions/native_plugins.py) · [工具校验](../../src/fat_fish/commands/native_tools.py) | [原生事件](../../tests/test_native_plugin_events.py) · [会话接续](../../tests/test_plugin_dialog.py) |

## 转发插件

目录 `src/fat_fish/integrations/core`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [forwards.py](../../src/fat_fish/integrations/core/forwards.py) | 将合并转发交给消息收集器 | `FatFishForwards` |

## 权限插件

目录 `plugins/fat_fish_core`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [main.py](../../plugins/fat_fish_core/main.py) | 把原生事件交给网关 | `FatFishGuard` |

## 健康插件

目录 `src/fat_fish/integrations/core`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [health.py](../../src/fat_fish/integrations/core/health.py) | 提供运行状态接口 | `FatFishHealth` |

## 启动页面

目录 `plugins/fat_fish_core/views/launcher`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [launcher.js](../../plugins/fat_fish_core/views/launcher/launcher.js) | 启动页交互 | — |

## 提醒插件

目录 `src/fat_fish/integrations/core`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [reminders.py](../../src/fat_fish/integrations/core/reminders.py) | 注册提醒和定时回调 | `FatFishReminders` |

## Linux 启动示例

目录 `examples/config`

| 文件 | 修改什么时看这里 | 关键符号 |
| --- | --- | --- |
| [dsh-deepseek-bwrap.py](../../examples/config/dsh-deepseek-bwrap.py) | 为 DSH 隔离模型访问，限制为 DeepSeek 服务 | `NoRedirect`、`sandbox_proxy`、`launch` |
| [dsh-readonly-bwrap.sh](../../examples/config/dsh-readonly-bwrap.sh) | 启动无网络只读探测 | — |
| [ffa-bili-ffmpeg-bwrap.sh](../../examples/config/ffa-bili-ffmpeg-bwrap.sh) | 隔离 B 站媒体转码 | — |
| [ffa.service](../../examples/config/ffa.service) | 设置 systemd 服务目录、资源和停止方式 | — |
