# 接口与扩展入口

## 按功能选择入口

新增聊天命令时，先看[命令注册表](../../src/fat_fish/commands/registry.py)如何分派显式输入，再沿[网关](../../src/fat_fish/gateway/platform_gateway.py)检查当前账号、会话和权限。涉及对外写入时，明确操作参数、确认时机以及如何核对最终结果，参照[二次确认规范](ARCHITECTURE.md#二次确认规范)。

| 范围 | 当前调用方式及边界 |
| --- | --- |
| Core | AstrBot 补丁调用 `PlatformGateway.run(event, downstream)`。正常请求进入下游，身份或权限未通过时停止事件。跨平台作用域与授权应由 Core 统一处理。 |
| Identity / Permission | `IdentityDirectory.resolve_principal(account)` 返回 Principal 与角色。`PermissionService.conversation(account, room, mentions=...)` 返回 Admission 或 None。原生证据由适配器提供，调用方在写入和发送前复核。 |
| Persona | `ChatSettings.prepare(event, message, admission)` 为当前请求设置偏好，`effective_notes(config, actor, group)` 读取有效附加说明。设置命令在受信 Gateway 调用并复核权限。 |
| Memory | 受信宿主创建 Access，存储服务接收范围、来源和授权信息。详见[记忆架构](MEMORY_ARCHITECTURE.md)。 |
| Provider | 通过清单、实例配置和受信工厂注册，输入、发送错误和生命周期见 [Provider 契约](PROVIDER.md)。 |
| 后台任务 | 提醒、B 站外部任务和 Agent 操作各有持久状态和执行入口。外部任务的调度、取消和重启恢复见 [外部任务运行时](BACKGROUND_RUNTIME.md)。 |
| 实例管理 | 当前由 `ffa.py`、[独立管理面板](../OPERATIONS.md#独立管理面板)、DeepSeek Harness 桌面设置和已有聊天命令提供入口。桌面设置复用宿主控制与 Core 的授权处理。现有调用方式见[管理运行时](MANAGEMENT_RUNTIME.md)。 |
| Plugin、Agent | AstrBot 插件使用宿主生命周期。代码另有 `AgentRegistry` 的注册、启停、健康、观察、计划、审批、执行与对账接口。它是带授权和证据的连接器机制。跨服务扩展协议见[后续方向](../ROADMAP.md)。 |

### 接入平台

新增平台时，先确定它提供聊天传输、活动来源还是独立工具。原生 SDK、事件转换、地址与权限证明放在适配层。统一身份、会话策略、记忆作用域和投递账本放在 Core。实现 Provider 时核对配置版本、能力声明、重复事件、撤回、重启及最后一次授权校验。

### 接入 Agent 与插件

接入现有 Agent 连接器时，使用 `Manifest` 声明工具和风险，通过受信宿主注册连接器、Access 与允许的能力。输入和审批须绑定同一操作与参数。回执记录操作结果，未知的外部写入先对账再重试。Bilibili 已有 Provider、通信和回执链路。扩展其它平台时复用 Core 调度和操作账本，将平台认证和对象差异保留在 Provider。

[Agent 注册](../../src/fat_fish/agents/registry.py) · [Bilibili 观察入口](../../src/fat_fish/agents/bili_whale.py)

第三方插件应复用现有可用接口，扩展范围通过能力和权限声明。接入前检查许可证、固定依赖、当前配置、作用域隔离和恢复行为。

### 交给 Windows Worker 执行的任务

[Windows Worker](WORKER_PROTOCOL.md)采用独立部署。接入点是经过 Core 授权的结构化任务，返回状态、进度、错误和产物。平台账号、原会话、确认和送达记录由肥鱼助手持有。本机工具、进程、原生会话和文件范围由 Worker 管理。现有 B 站外部任务继续使用自己的业务接口。
