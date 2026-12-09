# 当前架构

以 main 中的代码和锁定依赖为准。FFA Core 是由多个 Python 模块组成的进程内业务层。受管入口启动固定版本的 AstrBot。AstrBot 持有 OneBot 和 Lark 的原生连接，负责模型运行、原生会话历史和调度器。补丁把平台消息交给 FFA 处理，再由 AstrBot 完成下游执行。两个平台共用同一个 Core。

Mem0 在后台预热。平台连接和普通聊天可以先启动，长期记忆的召回与写入从预热成功后开始。停止时先等待预热交还其资源，再关闭记忆运行时。

| 模块 | 职责 | 源码 |
| --- | --- | --- |
| PlatformGateway | 转换后接入、身份命令、会话准入、回复协调、上下文准备 | [platform_gateway.py](../../src/fat_fish/gateway/platform_gateway.py) |
| CommunicationRuntime | Provider 状态、入站授权与去重、回复和主动投递、撤回核验 | [runtime.py](../../src/fat_fish/communication/runtime.py) |
| Provider 与适配器 | 转换原生消息，提供原生权限、引用、撤回及发送能力 | [registry.py](../../src/fat_fish/communication/registry.py) · [适配器](../../src/fat_fish/adapters/) |
| Identity / Permission | 平台账号绑定到 Principal，计算全局角色和当前会话准入 | [identity.py](../../src/fat_fish/core/identity.py) · [service.py](../../src/fat_fish/permissions/service.py) |
| Persona | AstrBot 选择基础人格，FFA 加载全局、个人及群内附加偏好 | [persona](../../src/fat_fish/persona/) |
| Memory | 记录活动和事实，维护有来源的卡片，按权限召回和清理 | [记忆架构](MEMORY_ARCHITECTURE.md) |
| Task 与 Plugin | 当前有提醒调度和 Agent 操作状态，宿主加载 AstrBot 插件 | [接口与扩展](EXTENDING_FFA.md) |

## 数据与状态

- `ProviderId` 由平台与实例组成，`Account.storage_key` 再加原生账号 ID。IdentityDirectory 持久化账号、已核验绑定、Principal、全局角色和群授权。QQ、飞书和 B 站可通过同一邀请与验证流程绑定到同一 Principal。仅支持定向轮询的适配器在发放邀请码前指定目标账号，并从验证所在的私聊回送结果。
- `Conversation.storage_key` 由平台、Provider 实例、Bot、会话类型、会话 ID 和线程组成。消息事件 ID 以完整会话键和原生消息 ID 哈希得到。消息去重、群权限、群人格、撤回和投递目标以会话为边界。
- FFA 私聊长期记忆跟随 Principal。群记忆跟随完整会话键。AstrBot 的原生会话历史仍按平台会话保存。授权、用途和来源决定记忆能否进入当前请求。
- 基础人格记录位于 AstrBot 的数据库，受管初始化将 `Persona_Master.md` 写入 `feiyu-v1`。FFA 的 ChatSettings 单独保存会话设置和偏好。个人偏好跨已绑定账号，群偏好作用于当前群。
- 会话准入返回 Principal、角色、模式和当前群管理权限。全局管理员身份由 FFA 管理。原生权限证据由适配器提供，并限定于对应平台与会话。
- Provider 包装层健康状态保存在进程内，去重和发送账本由 FFA 持久化。AstrBot 和原生 SDK 持有连接、心跳和重连。提醒保存任务状态、到期时间、目标和发送记录。
- 当前统一 Task、Work、Worker 和正式插件兼容层仍在[路线图](../ROADMAP.md)中。现有提醒状态和 Agent 操作记录是两个各自的机制。

[程序行为](MESSAGE_FLOW.md) · [Provider 契约](PROVIDER.md) · [数据与隐私](../DATA_AND_PRIVACY.md)

[AstrBot 插件锁定与兼容性](PLUGINS.md)
## 二次确认规范

所有需要用户二次确认的操作共用会话确认入口。用户审阅预览后，在原会话用同一账号发送 `/confirm` 执行最新一项待确认请求，或发送 `/cancel` 取消。界面展示用户核对所需的目标、范围、受众和变更。操作编号、版本、内容指纹和其他内部标识由 Core 保存和解析，用户无需复制或输入。业务本身需要的 QQ 号、UID 等账号标识仍可用来指定目标。

完整预览确认送达后开启 90 秒窗口。到期自动取消，旧请求不能恢复为待确认。修改内容须使旧确认失效，送达新版预览后重新计时。最新请求不可用、过期或取消时，确认入口不得回退到更早的请求。发起请求与确认都须核验主体、原会话及当前权限。Core 绑定精确操作、版本和内容，在外部副作用前再次复核并一次性领占；回执未知时只做对账。

图文动态在确认有效期内首次领占后，从领占时起最多可用 230 秒完成上传和创建，供固定版工具遵守两阶段之间的平台请求间隔。每张图片上传及创建前都复核原始版本、素材、发布账号和当前权限。执行中断或期限结束后，只允许对账。90 秒的用户确认时限保持一致。

注明用到二次确认的功能都应验收正常确认、取消、90 秒过期、修改后旧确认失效、不同账号或会话拒绝，以及重复消息最多派发一次。预先授权的自主策略遵守各自的审批与撤销规则。

## DeepSeek Harness 桌面管理

桌面插件通过已绑定的本机实例管理启动、重启、关闭和管理页的打开。Core 继续负责身份、跨平台准入、全局封禁与任务策略。名单保存和可逆的服务控制直接提交；对外发布等需二次确认的操作仍走所属业务的确认入口。

「聊天」设置页和「Bilibili → 账号」栏在底部展示只读健康检查。Bilibili 视图结合现有 BiliWhale 依赖体检和与 B 站有关的运行证据。桌面启动先尝试启动已登记的 SnowLuma，核心可用后如果 QQ 尚未连接，打开原登录页。AstrBot 启动前检查管理端口是否可绑定。 桌面启动选择由管理层持久化并在进程启动前传给网关。QQ 和飞书使用原生适配器的启用配置，Bilibili 单独控制 Provider、队列和授权写入入口。选择变化时重启共享核心，单独启动 SnowLuma 不触碰核心。桌面启动 SnowLuma 使用已校验的官方 Launcher，在 Windows 后台运行并将输出保存到本地。Core 的设置快照记录进程 PID、QQ 是否配置、飞书长连接状态、近期通过账号验证的 Bilibili 私信轮询状态，以及独立任务运行时本次启动检查。插件服务器异步缓存本机管理脚本的只读探测，合并 QQ 连接证据和 SnowLuma 回环控制台可达性。只有正在运行的实例与快照 PID 一致时才采纳 Core 快照。下发字段限显示名称、状态、解释和检查时间。一次刷新无需写入设置或调用模型。启动握手在当前启动的检查已登记失败且释放租约后，间隔 2 秒自动重试一次。等待期间外部队列可继续处理其他工作，重试沿用同一独占租约和关闭流程。 [桌面设置](../OPERATIONS.md#deepseek-harness-桌面管理)

上一进程的启动检查如果仍占有过期租约，调度器先通过持久守卫确认原进程及隔离单元已退场。确认后在同一次核心启动中登记一个新的检查版本，再让队列领占。守卫未能确认时保留原租约。检查后的自动重试仍以本次登记版本为准。
