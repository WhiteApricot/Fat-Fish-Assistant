# Provider 接口与生命周期

## LLBot 独立协议试运行

Windows 和 Linux 共享 [LLBot 配置检查](../../fat_fish_management/llbot.py) 和 [OneBot 监听校验](../../fat_fish_management/onebot_config.py)。保留 feiyu-onebot 实例标识、机器人身份与私聊绑定。单实例下只启用一个 QQ 通信端，切换前停止原服务。

按[官方配置说明](https://luckylillia.com/guide/config)安装 NTQQ 协议、OneBot 11 与 FFmpeg 媒体插件。单独安装系统 FFmpeg 不能替代该插件。LLBOT_ARGS 包含试运行使用的插件列表和独立协议选项。direct_environment 返回传给受管子进程的配置，包含私密信息，禁止打印或拼进命令行。WebUI 只绑定回环地址，客户端签名令牌和反向 WS 令牌分开保存。云端通过 SSH 转发使用管理页。

在仓库根目录执行以下只读核对，路径替换为实际实例、插件配置目录和签名令牌文件。检查以 9.0.13 的默认实例结构为基准，不访问外网。

```text
python -m fat_fish_management.llbot --instance INSTANCE --data LLBot/data/instances/default --auth-file PRIVATE_TOKEN_FILE
```

命令验证本地令牌格式、账号一致性和唯一启用的反向连接。实际模式、监听范围、签名服务授权与在线状态须另行核验。运行总览应同时满足 OneBot 就绪、机器人在线及身份匹配。切换失败时停止新服务后再恢复原服务，避免重复消费。

## 从配置到可用连接

[ProviderRegistry](../../src/fat_fish/communication/registry.py) 解析平台定义和实例配置，工厂负责创建具体对象。[CommunicationRuntime](../../src/fat_fish/communication/runtime.py) 管理实例启停、准入与发送。检查平台为何收不到消息时，依次确认实例是否被选中、包装层是否启动、原生连接是否已认证，以及当前账号是否通过准入。

`ProviderRegistry` 从内置 JSON 清单与受信 Python 包加载定义。外部包使用 `fat_fish.communication_providers` entry point，发行包须列入 `trusted_packages`。实例配置为 schema 2，指定 provider、platform、instance、bot、enabled 与选用的 config。重复标识、未知能力、依赖缺失或无效配置会被拒绝或跳过，细节见注册实现。QQ、飞书和 B 站各允许一个运行实例。若同一平台配置了多个有效的已启用实例，就拒绝启动该平台的这些实例。

## 工厂和实例契约

| 接口 | 调用约定 |
| --- | --- |
| 工厂 | 接收 ProviderId、机器人、ProviderContext 与配置，返回符合 manifest 和能力定义的 Provider。 |
| `start()` / `stop()` | 异步打开或关闭 FFA 包装层及钩子。由 Runtime 串行化同一实例的生命周期。 |
| `healthy()` | 返回包装层健康判断。检查失败可产生 unhealthy 状态。`health_snapshot` 返回启用状态、错误类型、尝试次数和时间。 |
| `send_checked(target, message, allowed)` | 异步发送，实际提交前调用授权回调。提交前明确拒绝可报告 `NotSubmitted`。已提交且结果不明应交给账本核验。 |
| 核验、撤回和就绪探针 | 仅在相应能力可用时接入。核验要绑定当前账号、机器人和会话。投递就绪探针供提醒等主动发送逻辑调用。 |

Runtime 先检查目标地址、权限和声明能力，并按操作 ID 去重。`send` 对已领取的操作返回 `False`，新提交成功返回 `True`。权限缺失、能力不足或 Provider 不可用按错误类型反馈，发送异常按是否已提交维护账本。回复走 `reply`，直接复用当前原生事件的发送入口并复核授权。

QQ 和飞书发送 Work 文件时使用 `Media.filename` 中的显示名称。飞书通过上传接口的 `file_name` 传入这个名称，文件内容从 `Media.reference` 指向的本地缓存读取。未指定名称时，飞书使用本地文件名。文件上传成功后，适配器复核目标和授权，再发出带文件键的消息。

启动和停止失败记录为 `start_failed` 或 `stop_failed`。失败隔离到对应实例。启动失败可重试，停止失败应先完成清理；QQ 与飞书的原生重连还需由 AstrBot 或平台 SDK 执行。FFA 的 enable/disable 操作包装层，宿主退出先停止接收新任务，给已进入的原生消息管线最多 20 秒完成，随后取消剩余管线并保留可恢复入站，再停止两端及关闭回复账本。

[接口实现](../../src/fat_fish/communication/runtime.py) · [定义与配置](../../src/fat_fish/communication/registry.py) · [配置示例](../../examples/config/ffa-communication.json) · [双平台运维](../DUAL_PLATFORM.md)

## B 站接入

平台接入由原生账号和工具进程、持久后台任务、统一聊天与授权三部分组成。普通私信调用与 QQ、飞书共享的 `CommunicationRuntime`。阅读及后台写入由业务模块调用 BiliWhale 对应桥接程序，各自校验账号、目标、授权和原生回执。

- [阅读、探索、建卡与推荐](BILIBILI_READING.md)
- [评论、动态、互动授权与公开回读](BILIBILI_INTERACTION.md)
- [外部任务与 DeepSeek Harness 运行时](BACKGROUND_RUNTIME.md)

### 账号与私信

主人在认证私聊用 `/bili access <UID>` 只读查询一个 B 站账号当前身份。已验证的主人列入主人层。其余账号按当前 Bot 的出向关注，或已验证的 B 站绑定和同一身份当前有效的 QQ／飞书聊天资格，判定是否属于肥鱼助手用户。只观察到对方关注 Bot 时，仍按陌生用户处理。关系桥在独立登录下核验两个关注方向，按现有期限和修订复核观察。平台互关、回执和送达能力仍单独核验。

### 轮询、收件和普通私信

BiliDmService 由 PlatformGateway 装配。先在实例配置 `ffa-communication.json` 登记唯一 `bilibili-inbox`，平台为 `bilibili`，`bot` 与 `FFA_BILI_BOT_UID` 一致，`config` 为空对象。配置固定 BiliWhale 与独立 Bot 登录，并显式设置 `FFA_BILI_ENABLE_PRIVATE_CHAT=1`。

只有当前已验证绑定的主人进入日常私信轮询，约每 300 秒读一次，首次只建立游标。其他用户仅在当前绑定挑战期间读取验证消息，成功后走一次确认回执。未发起绑定的陌生私信不进入轮询。主人私信文本交给共享的 AstrBot 与 FFA 聊天管线，与 QQ、飞书共用人格、Principal 记忆和回复账本。B 站单轮合并为一条纯文本。

短期上下文按原会话隔离，流式、主动推送和附件仍受该 Provider 的能力限制。送达前校验当前绑定、私信可达性及平台关系。回读匹配账号、会话、原生 ID、时间和正文指纹，结果未知时保留原回执供核验。

B 站普通私信只有在已核验对端和当前会话授权有效时才建立本平台 Principal。授权只在普通聊天交付窗口内写入临时原生准入，结束即关闭。互关和会话准入均不会链接其他平台 Principal，也不会永久提升成员角色或打开私人记忆查询。

### 账号绑定和授权变更

跨平台账号绑定统一通过 `/invite` 和目标平台私聊的 `/link`。B 站用 `/invite bili <B站UID>` 指定目标，挑战有效期 180 秒。当前 Bot 只在挑战有效期间每 15 秒查收该目标的验证消息。Core 核对源账号、目标账号、适配实例、Bot 和验证时间，过期后停止查收。验证和待发回执在同一身份事务中保存，成功后向发送 `/link` 的 B 站私聊尝试发出一次绑定确认，独立回读后记为已送达。

短时重启可恢复未领占的回执，已领占的未知结果留待查询。验证消息不进入普通收件箱、模型或记忆。恢复到独立实例时保留已验证身份绑定，清空尚未验证的挑战和待发回执。管理端清除继承的 Bot 登录路径，停用 Bilibili 并重置缓存关系和旧平台授权。已进入账本的原生回执保留，后台自动互动、发布、媒体外传和自动推荐任务不能继承旧授权继续执行。

主人绑定或会话许可失效后，B 站私信服务清空待交付正文和游标，保留去重标识。宿主轮询启动也会补做已撤权清理。暂存事务校验授权代次；旧轮询即使在撤权后返回，也不能复写清理后的记录。

### 私信发送与读取能力

`WhalePrivateReader` 使用独立 Bot 登录和固定工具的流量保护，收件、关系查询及发送前核验均绑定实际 UID。`BiliPrivatePoller` 在读取前后核验对端和有效授权。首次轮询写入起始游标，之后将撤回和游标同事务保存。交付前的消息保存带授权修订，撤权后返回的旧轮询无法复写。持久队列将原生消息投影为 `MessageEvent`，调用 `CommunicationRuntime.receive`。宿主接收账本提交后清除暂存正文，结果不确定时依赖接收去重，禁止再次交付同一原生消息。

主人从 B 站私聊提交的后台阅读使用持久任务回执。执行和回送都复核原私信、同一 Principal、同一 Bot 及当前私信授权代次。原消息撤回、撤权和换绑均阻止后续投递。后台只在指定账号和会话的任务上下文内使用经过实时核验的私聊权限。入队回执有原生 ID 时，后续结果至少等待该回执在通信账本中的时间加上固定工具独立配置的私信间隔，默认 60 秒。

间隔结束后再复核授权和任务有效期，通过原生回执账本发送一条纯文本结果。读取失败仅显示已登记的原因，旧结果沿用通用失败提示。等待窗口内无法开始投递或明确在提交前被拒绝时，交由队列维护继续检查，直至任务过期。原生账本已有已提交或未知状态时结案，避免重复发送。

Windows 和 Linux 受管入口读取实例私有的 `ffa-bilibili-runtime.json`，用于非秘密的 Bilibili 启动参数。非禁用项以继承进程设置为先，Linux 服务可使用 `EnvironmentFile` 注入。同一解析规则用于桌面启停、健康状态与实际启动。进程环境或实例文件显式停用 Bilibili 时，实际启动将关闭 Bilibili 能力开关。桌面只保存实例配置，继承的环境值不会写回实例文件。凭据继续沿用既有私有登录文件，DSH 模型运行参数仍由独立运行时配置管理。
