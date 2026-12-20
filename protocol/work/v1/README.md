# Work 协议 v1

肥鱼助手处理平台消息、身份核验、提问和结果送达。Windows Worker 负责按本机设置执行任务。两端只交换任务数据和授权信息，平台凭据、聊天地址、账号标识留在肥鱼助手。

实现时先看[通用消息字段](envelope.schema.json)和[动作参数](actions.schema.json)。两端分别校验动作参数、当前授权和本机运行条件。处理顺序与代码位置见[开发者指南](../../../docs/developer/WORKER_PROTOCOL.md)。

## 配对与连接

1. 同机配对时，肥鱼助手用 Windows 当前用户的数据保护功能（DPAPI）封装邀请。邀请包含回环地址、固定的服务证书、设备编号、凭据版本和十分钟的导入期限。Worker 命令行导入邀请，用 DPAPI 保存凭据。服务端保存凭据摘要。
2. Worker 主动连接 `/work/v1/connect`，通过 TLS 验证对端身份后出示设备凭据。明文回环连接只供显式启用的模拟集成测试。轮换凭据时先停用旧摘要、撤销活动授权，再接受新连接。
3. 每个 JSON 控制帧最多 64 KiB，包含 `version`（值为 1）、`type` 和 `message_id`。Worker 用 `hello` 声明能力，服务端在 `hello.ok` 中返回 `connection_id`。后续请求带当前连接编号，关联响应通过 `reply_to` 指向请求。重连后拒绝旧连接的帧。

## 同步设备开关

`settings.sync` 是可选能力。Worker 在 `hello.capabilities` 声明支持，服务端在 `hello.ok.capabilities` 中确认后才启用。旧端没有声明或确认时，两端保留原任务收发流程，面板不显示设备开关。

| 消息 | 发送方 | 字段与处理 |
| --- | --- | --- |
| `device.settings` | Worker | 配对成功或本机设置变化后，发送完整的 `revision`、`paused` 和 `features`。后续有新版本时替换旧快照 |
| `device.configure` | 肥鱼助手 | 主人在管理面板提交 `chat/work-feature`，值依次为开关键、`on` 或 `off`、当前版本。只发送 `key`、布尔值 `enabled` 和 `revision` |
| `device.settings` 确认 | Worker | 核对功能可用性和版本后返回当前完整快照，附 `reply_to` 指向请求的 `message_id` 和布尔值 `accepted`。拒绝更改时同样返回当前状态 |

每帧还须携带通用字段和当前 `connection_id`。版本为 32 位小写十六进制串。每个功能仅含 `key`、`label`、`group`、`enabled`、`available`，开关键必须唯一并列入[协议白名单](envelope.schema.json)。最多 64 项，名称和分组各不超过 48 个字符。设备和主人面板共用同一组功能开关，两端都能重新开启任一端关闭的功能。仅当缺少相应设备配置或上级开关关闭时，功能显示为不可用（`available=false`）。设备暂停状态只读。连接配置、授权范围、文件路径、脚本和密钥均不接受远程写入。

同一连接同时只处理一条更改。服务端只信任当前认证连接的回执，收到匹配请求、明确接受且开关状态一致的快照后才报告成功。5 秒未获确认时结果未知，禁止自动重发，等待设备重新上报。断连、撤销、连接替换或能力移除后停止展示旧快照。

## 任务状态和重放

| 消息 | 接收方要做的事 |
| --- | --- |
| `task.submit` | 检查 `task_id`、`action`、`params`、`authorization`、`limits` 与 `submit_by`。先持久化再接受。按任务号和不可变提交内容的摘要去重，重试前核对上次派发结果 |
| `task.accepted`、`task.rejected` | 记录设备是否接受。实际执行结果由后续事件给出 |
| `task.event`、`task.snapshot`、`task.ack` | 按从 1 开始的 `seq` 保存事件顺序，持久化后确认。聊天送达另记 |
| `task.query`、`task.cancel` | 查询或请求停止已有任务。收到取消请求后，还需核对资源清理结果 |
| `task.answer`、`task.approval` | 传回待处理的 `request_id` 和回答文本，或预览摘要与 `approved` 布尔值。请求和授权都有效时只能处理一次 |
| `grant.renew`、`grant.revoke` | 续期或撤销指定任务的授权 |

连接中断时保留任务状态。支持 `task.query.result` 的 Worker 在 `hello` 中声明该能力。收到 `report_position: true` 的查询，先按序重放缺失事件，再通过 `reply_to` 关联查询，返回任务号与 `found`。只有找到任务时才带状态和序号。序号 0 表示已接受，尚未产生首条事件。旧版只重放事件。[查询不到任务的示例](fixtures/query-missing.json)不能作为再次执行的授权。

项目脚本只有一个候选时，审批可在 `choices` 中提供 `remember_project`、`register_script`。批准方可在 `preference` 中带回一个已提供的选项。省略时只批准这一次。

## 角色与文件操作

协议只接收 `owner` 和 `global_admin`。主人可请求本机开放的动作，仍需满足相应确认条件。全屏、选择其他窗口及允许的备用截图方式限主人使用。管理员可请求已审查的共享区域或主屏彩蛋，不能列举主人窗口、读取文件、启动引擎或检查他人的任务。

可信 QQ 群成员请求共享截图或主屏彩蛋时，肥鱼助手核验成员和信任版本，映射到 `global_admin`。`effect.play` 的目标可为 `primary`、`all` 或 `screen.list` 返回的 `display:N`，管理员仅限 `primary`。交互弹窗只返回按钮序号，由肥鱼助手将选择发回经核验的原私聊或可信群。

仅主人可用 `file.stat` 查询登记目录中已有文件的摘要与目标标识。覆盖前的确认绑定 `expected_sha256` 和 `target_identity`。Worker 在本地文件事务提交时再次核对两项。

## 附件传输

1. `artifact.offer` 提供 `task_id`、`transfer_id`、`artifact_id`、`filename`、`content_type`、`size` 和 `sha256`。协议实现的单件上限为 256 MiB，本机设置与平台可进一步限制。
2. 每个二进制帧依次写入传输编号的 16 字节 UUID、8 字节大端无符号偏移量和最多 256 KiB 数据。`artifact.ack` 返回已经持久化的偏移量及 `receiving` 或 `ready`。
3. 收到 `artifact.commit` 后核对长度、摘要与授权，原子完成暂存后才确认 `ready`。此时接收端已有完整附件，平台发送结果仍需单独记录。
