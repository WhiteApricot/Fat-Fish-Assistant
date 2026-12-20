# 一条电脑任务如何执行

聊天进程中的 Work 服务记录谁发起了请求、当时有哪些权限、任务执行到哪一步，以及结果是否已发回原会话。Windows Worker 独立安装，保存本机配置、执行记录、临时文件和引擎会话编号。两端通过 [Work v1 协议](../../protocol/work/v1/README.md) 交换任务。

## 连接和功能开关

工作端独立安装，不导入聊天实例。客户端仅依赖已配对的协议对端和设备配置。可用不加载聊天核心的隔离协议夹具验证消息、授权和回执。支持的在线运行方式仍限一个已配对的实例，未开放无认证任务入口。

远端配对由 Windows 生成设备凭据并通过当前用户 DPAPI 保护。管理员通过可信通道接收校验值并使用 `setup_work.py --accept-device` 注册，服务器返回请求编号、期限、设备标识、回环端口和公开证书。必须保证请求和回执的来源可信。更换设备使用 `--replace-device`。服务端只监听回环地址，[连接设置](../WORK_WINDOWS.md#连接远程实例)中的 SSH 转发只改变本机到达该地址的路径。两端继续执行 Work v1 的证书、设备身份、授权期限与任务检查。

`features.sqlite3` 在本机保存工作端的开关和暂停状态。两个界面共同使用 `features.configure` 的版本检查。设备快照仅传功能行、状态和版本。实例不接收 Windows 路径、凭据或脚本内容作为设置。面板必须等当前连接的真实回执，不能根据已发送命令推断成功。断开、替换连接或失去授权时清理对应投影。排查从 `tests/test_work_settings_sync.py`、`tests/test_work_remote_pair.py` 与工作端的 `test_connection.py`、`test_settings_sync.py` 开始。

## 按处理阶段定位代码

| 阶段 | 入口与检查顺序 |
| --- | --- |
| 聊天入口 | [commands.handle](../../src/fat_fish/work/commands.py) 解析命令。先查当前会话与角色，再看 [project_intent](../../src/fat_fish/work/project_intent.py) 提取的项目线索和 [choose_session](../../src/fat_fish/work/session_router.py) 选择的引擎、工作区与历史任务 |
| 建立任务 | [WorkService](../../src/fat_fish/work/service.py) 保存来源和请求。[store](../../src/fat_fish/work/store.py) 持久化状态。[transport](../../src/fat_fish/work/transport.py) 负责设备连接，[protocol](../../src/fat_fish/work/protocol.py) 校验消息 |
| 本机执行 | 按[执行端源码地图](MODULES.md#windows-任务执行)找具体动作。项目搜索看 `project_search.py`，隔离副本和应用补丁看 `workspaces.py`，Codex 提问看 `codex_app_server.py`，DSH 原生会话看[桌面桥](../../worker/windows-worker/dsh-plugin/README.md) |
| 交互和传输 | [approvals](../../src/fat_fish/work/approvals.py) 关联问题和回答。[artifacts](../../src/fat_fish/work/artifacts.py) 管理文件传输。[overwrite](../../src/fat_fish/work/overwrite.py) 绑定预览时的目标文件 |
| 返回聊天 | [presentation](../../src/fat_fish/work/presentation.py) 整理用户可读状态，[delivery](../../src/fat_fish/work/delivery.py) 发送消息和附件，[recovery](../../src/fat_fish/work/recovery.py) 处理断线后的状态核对 |

聊天回执和本机终端文本用任务号的前 8 位作为短号。解析短号时必须唯一匹配，重号时只提供可区分的更长前缀，收到明确选择后才执行。协议消息和本机 CLI 的 JSON 输出保留完整任务号。

遇到「本机已完成，聊天没收到」时，用同一任务号依次检查 Worker 最后一条事件、FFA 已保存的事件序号、附件是否就绪以及平台发送记录。重复执行原命令可能再次写文件或启动脚本。只缺附件时优先查 `/work fetch`。

## 身份和平台

私聊沿用平台身份与角色。主人可调用已启用的本机能力，全局管理员可请求登记的共享区域、重新领取自己的共享截图及使用主屏彩蛋。QQ 可信群按本群的信任版本和实际成员身份授权，成员仅可请求共享截图和主屏彩蛋，含带按钮的交互弹窗。群内选择由 OneBot 核实原消息和成员身份后回原群。主人私聊设置的彩蛋总开关和分项开关持久化在 Work 目录的 `effects.sqlite3`，默认开启，在生成文字前和任务提交时检查。FFA 在派发和送达时核对群权限，把可信群任务映射为协议中的 `global_admin`。Worker 再验证角色、桌面和本机资源授权。平台凭据和会话地址留在 FFA 侧。

主人私聊可用 `screen.capture` 指定 `target` 为 `window:应用名`、应用名或登记别名。窗口任务超时为 330 秒，包含 `waiting_input` 的五分钟选择时间。候选过多或无法唯一确定时报 `target_ambiguous`，禁止回退到主屏。截图只返回图像产物，系统回执不包含 OCR 或辅助功能提取的文字。自然语言取图通过 AstrBot 原生图片工具结果交给模型。非主人私聊和可信群仍只允许 `shared` 的已登记裁剪区域。

[桌面设置](../../src/fat_fish/gateway/desktop_work.py)通过本机管理入口启动、停止和重启 Worker。设备连接状态与本机进程状态分开判断，避免重复启动。还有活动任务时先完成任务再停机。「运行总览」的健康检查可据此区分设备离线与整个聊天服务离线。[effects](../../src/fat_fish/work/effects.py) 统一读写聊天命令和设置页的开关。升级时将爱心、烟花的开关合并到 `animation`，任一旧项关闭就保留关闭。

OneBot 私聊图片沿用原发送能力。普通文件通过验证过的附件来源取得字节，再经任务协议传送。平台返回文件标识时记录受理，收到可核对投递证明后再标记送达。结果未知时保留原任务及送达记录。

## 配对、动作和引擎

本机配对从受信回环 WSS 开始。FFA 侧只保存设备凭据的校验值。Worker 通过当前 Windows 用户的 DPAPI 解出凭据。Worker 独立校验服务端证书。未配置 Work 的现有 FFA 实例照常启动。

直接命令经已注册的 Work 动作执行。DSH 和 Codex 适配保留引擎自己的版本、配置和任务事件。后台任务的活动范围由本机策略约束。App 续接依赖持久会话和已通过验收的桌面宿主。所有上游运行时均以独立依赖、配置或插件接入。 [Windows 操作说明](../WORK_WINDOWS.md)

### 项目搜索和脚本授权

`project.lookup` 的 `find` 和 `get` 接受项目别名、`location` 路径片段、`extensions`、`date` 或 `date_from` 至 `date_to`、`terms` 和 `filename_hint`。自然语言的 `search_text` 为补搜保留原意。Worker 通过 `waiting_input` 询问候选，通过 `waiting_approval` 确认单个待授权目标。

[项目登记](../../worker/windows-worker/src/fat_fish_worker/projects.py)统一解析目录。[检索目录](../../worker/windows-worker/src/fat_fish_worker/search_catalog.py)在本次请求内保存文件身份、位置和修改时间。[原生工具](../../worker/windows-worker/src/fat_fish_worker/search_tools.py)加速遍历和匹配，[正文提取](../../worker/windows-worker/src/fat_fish_worker/document_text.py)读取已打开的文件。[DSH 工具](../../worker/windows-worker/src/fat_fish_worker/search_agent.py)复用后台 SDK、单次 MCP 服务和原会话提问。搜索引擎仅能提交本次工具已返回的编号。选定文件后回到 [lookup](../../worker/windows-worker/src/fat_fish_worker/project_search.py) 复核文件身份、处理选择和传输。

保存项目别名只确定后续搜索目录。登记脚本还绑定本次脚本和解释器的版本。单候选审批通过 `choices` 明确哪些选项可用，批准时可带 `remember_project` 或 `register_script`。两端都检查请求编号、预览摘要和选项。

### 模型与会话接续

`agent.models` 返回已启用引擎的模型与思考强度。`agent.run` 可接受同一工作区的历史任务号 `resume_task_id`、`model` 和 `effort`。原生会话标识保存到 Worker 的映射表。Codex 报告原会话已有写入方时返回 `native_session_in_use`，该错误无法确定占用进程。主人在原私聊引用该失败回执可重试一次未启动的只读接续。

Worker 启动 Codex 的 app-server 和 exec 时都显式传入 `windows.sandbox="unelevated"`，避免继承桌面应用的提权安装设置。任务使用原有的只读或隔离编辑策略。非提权沙箱的网络隔离较弱，不能按路径拒绝读取。参见 [Windows 沙箱说明](https://developers.openai.com/codex/windows/)。

## 回执和恢复

`file.get` 和 `project.lookup` 的取件结果可附带 `file_excerpt`。Worker 从实际传输副本提取最多 600 字，随任务结果保存。网关用产物编号、名称、大小和摘要匹配已收文件。`work/context.py` 过滤敏感内容，并为旧版 Worker 保留纯文本读取。`work/delivery.py` 在发送时携带片段，成功送达后才记录为发出的附件。

同一身份和会话的近期上下文保留 30 分钟，最多 16 条。`gateway/platform_gateway.py` 将主动消息、系统回执、普通回复、流式输出和附件记入同一缓冲区。`fat_fish_core` 给下一轮提供最近两条程序结果、两个文件和四条助手回复，未解析媒体仅记录类型或名称。附件摘录随当轮消息的 `extra_user_content_parts` 一起提交，系统提示保留其余回执。片段只作为参考资料，不能授权执行操作。

FFA 在一次事务内保存任务事件和待投递记录，再向 Worker 确认。待投递表按任务保留当前有效版本，平台操作编号区分状态、摘要分段和附件。旧回调只能结算自己领取的版本。启动后独立扫描未结算记录，复核原会话权限和问题有效期。平台已接受的分段沿用原操作编号去重。明确未发送的结果最多尝试五次，无法确认送达时停下自动补发。人工取件使用新的请求编号。

Worker 在 hello 中声明 `task.query.result`。只有支持该能力的连接收到带 `report_position` 的查询。Worker 按顺序重放事件后返回与查询消息关联的任务位置。已接收但尚无事件时序号为 0。查询不到记录时不重放执行指令。

新连接先扫描上次未完成的任务，再接受新任务。这样刚提交的任务不会同时收到恢复查询。恢复扫描先记下本轮最大的行号，再分页读取。每页最多检查 64 条活动任务或 32 条缺附件任务。对需要核实的任务每 10 秒检查一次，三轮后仍不能核实时显示结果待核对。旧端沿用事件查询，未确认提交也有等待上限。

同一任务的进度、终态和人工取件共享本任务的锁。不同任务最多并行投递八项自动通知。清理程序逐项取得任务锁，避开待投递产物。租约每 30 秒独立续期，结果待核对的任务不自动续期。

### 升级和回退

升级时先停止接单并备份任务库，再升级接收端和 Worker。新增表不回填旧终态。回退前先保存未投递结果并核对两边任务记录，旧程序不能自动处理新版的待投递表。

## 聊天显示规则

引擎任务的首条终态消息引用原指令。自然语言任务另发人格摘要，斜杠任务省去摘要。原文附件独立发送。每个待回答或待审批的问题单独引用原指令。
