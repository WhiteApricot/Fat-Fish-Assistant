# 安装、启动与数据恢复的实现

排查启动问题时，先确定故障发生在哪个进程。桌面脚本收集参数并显示进度，[controller.py](../../fat_fish_management/controller.py) 解析命令，[manage.py](../../fat_fish_management/manage.py) 检查实例和发行物，[run_chat.py](../../fat_fish_management/run_chat.py) 启动聊天宿主。

如果命令已成功启动宿主，但 QQ 仍未连接，继续查[连接状态](../../fat_fish_management/connection_health.py)中的账号和认证信息。安装进度、宿主进程、管理页响应和平台连接分别反映不同阶段。

## 入口与文件归属

Windows 目录的一键启停若绑定本机配置，由 scripts/desktop/Invoke-BoundInstance.ps1 调用同版本 desktop_controls，复用实例校验、平台选择和启停锁。旧安装登记的安装、启动和换机 CMD 通过 `scripts/desktop/Invoke-Desktop.ps1` 收集交互输入。`Windows/Fat-Fish-Assistant.ps1` 调用 Python 管理入口 `ffa.py`。管理命令由 `fat_fish_management.controller` 解析，输出包含退出状态、进度或结构化结果。交互密钥通过 stdin 传入。

安装根目录保存组件和实例登记，每个实例分别保存 `instance.json`、发行物引用、私有配置、数据和日志。双击入口读取当前用户登记，组件进程继续由各自的管理入口检查。

### 安装身份、依赖和实例初始化

`controller.owned_root` 与 `state` 核对受管安装身份和状态。安装、安装修复及换机由安装锁协调。`dependencies` 按包锁和外部源码清单取得依赖并应用具有前后哈希的固定补丁。`instance.initialize` 按锁定发布物创建实例、受管插件选项和原生人格。`seal_release` 和 `verify_release` 核验发布文件清单，`verify_plugins` 检查实例中的受管插件。安装修复先比较源版本、补丁和依赖指纹，再走受管切换流程。环境不匹配时返回问题与退出码。

连续消息插件的自适应防抖提示由 `dependencies.patch_debounce_hint` 统一为平台无关的说明。新装与复用已验证发行物均在暂存目录执行，原始与已更新的配置文件按各自 SHA-256 区分，其他内容会中止构建。更新插件版本时复核字段与两份摘要。已有实例通过正常的停机升级同步该配置定义，保留用户设置。

### 桌面进程的输入与输出

桌面和命令行通过 `Invoke-FfaManagedProcess` 采用同一套 Windows 参数规则。交互凭据以 JSON 从 stdin 发送，stdout 保留完整结果，stderr 可逐行接收状态，主进程读取真实退出码。桌面安装通过 stderr 的版本 1 安装阶段事件更新五步进度。普通命令行输出可读进度。

从 PATH 自动选择 Python 和安装引导共用解释器探测。显式指定解释器时，检查命令报告 Python 版本，安装由依赖部署流程核对实际环境。 [进程入口](../../scripts/desktop/Invoke-ManagedProcess.ps1) · [解释器检查](../../scripts/build/Test-ManagedPython.ps1) · [安装进度](../../fat_fish_management/install_progress.py)

## 生命周期

1. `manage.prepare_start` 从实例状态选择已校验的发布物。实例锁内检查是否已停止、是否有未完成升级或换机，以及已有进程是否属于该实例。Linux 服务通过同一受管校验边界启动。
2. `run_chat.py` 在运行中的 Python 循环预加载所需平台 SDK，启用受管 SQLite，再启动 AstrBot。原生管理页、QQ 与飞书连接、LivingMemory 和独立后台任务分别报告就绪。管理页已启动只能证明管理入口可响应，QQ 需要真实的已鉴权连接及账号匹配。
3. 停止先通知宿主，让网关停止接受新工作，并等待调度器、工具进程、记忆工作线程和数据库完成收尾。旧运行标记存在时，`recover_stale` 校验 PID 和实例归属，确认旧进程退出后验证数据完整性，才允许恢复启动。

`controller.daily_start` 复用实例归属和当前运行状态。Windows 的桌面选择限制本次启动的组件及平台。LLBot 使用独立协议、系统 Node.js 与回环 WebUI。DeepSeek Harness 管理插件的只读健康视图将宿主快照与本机进程对应后展示。 [桌面设置](../OPERATIONS.md#deepseek-harness-桌面管理) · [平台状态](ARCHITECTURE.md#deepseek-harness-桌面管理)

绑定实例的一键脚本、独立面板和 DeepSeek Harness 通过 `desktop_controls` 共用实例的 `.desktop-platform-lock`。核心启停、平台切换和单独启停或打开 LLBot 互斥。完整停机遇到冷启动时最多等锁 120 秒，超时应重试。取得锁后先正常停止核心，再停止受管 LLBot，避免损坏的平台配置阻止核心退出。单独操作 LLBot 遇到忙碌状态会立即返回失败。

旧安装登记的 `daily_start` 仅在启用 QQ 后检查通信端。已启动或复用受管 LLBot 时，最多等待 12 秒重新读取当前实例的连接状态。结果中的 `qq_enabled` 表示平台选择，在线情况以 `connection.onebot.connected` 为准。未启用 QQ 时，完成状态只取决于核心就绪情况。

## DeepSeek Harness 设置通道

`BiliSettingsMailbox` 使用受管实例的私有目录。桌面服务写入 `request.json`，内容有请求 ID、设置页、操作、位置参数和创建时间。`SettingsRequest.parse` 校验白名单、参数长度和值类型，并将授权时间转换成所选时区的带偏移时间。请求超过 30 秒、文件过大、目录不属于受管边界或文件不是普通文件时会拒绝。

Core 通过原子重命名领取到 `processing.json`，查找当前可用的主人会话，再进入与聊天命令共用的授权和设置逻辑。结果原子写入 `result.json`，客户端用同一 ID 关联。进程中断留下 `processing.json` 时，下一次领取会报告前一请求结果不确定，客户端先读取 `state.json`。

状态文件只提供设置投影和健康信息。BiliWhale 登录与平台凭据由各自的原生存储持有。 [请求实现](../../src/fat_fish/external_platform/dsh_bili_settings.py) · [桌面插件设置](../../examples/dsh/ffa-bilibili-settings/README.md)

## 管理面板与宿主接口

[启动说明](../OPERATIONS.md#独立管理面板) · [共享组件](../../examples/dsh/ffa-bilibili-settings/client.js) · [桌面服务](../../examples/dsh/ffa-bilibili-settings/server.mjs) · [独立服务](../../panel/server.mjs) · [浏览器适配](../../panel/boot.js)

独立模式一个 Node 进程固定一个实例，启动时读取受信配置。更换实例需重启并重新登录。DSH 继续用原插件 ID `ffa-bilibili-settings`，仅注册一项「肥鱼助手」。桌面模式使用宿主的会话与本机来源检查，独立模式附加口令、会话和角色检查。两者都复用原设置通道。独立面板的操作历史只反映经该服务提交的请求。

| 原桌面入口与动作 | 新页面 | 执行路径、依赖与离线行为 |
| --- | --- | --- |
| 聊天健康检查、刷新 | 运行总览、长期记忆 | `healthView` 对照进程与快照。主人私聊使用 `memory` 查状态、开关、搜索、更正与内容卡，按发起会话隔离结果。群记忆和删除留在原会话 |
| 聊天启停、选择平台、仅启动单平台、打开控制台 | 运行总览 | 桌面模式通过 `hostAction` 调用 `desktop_controls.py`。独立面板使用控制台代理，公网访问需要核心在线验证主人身份 |
| 聊天使用模式、联网、自然语言指令、全局偏好与恢复、本人私聊偏好、自主兴趣增删与学习 | 聊天与指令、我的私聊 | 模式切换经宿主，其余经 `chat`、`bot` 设置请求，依赖核心与主人身份 |
| 群准入、账号封禁与移除 | 群聊管理 | `platform-access` 校验平台、名单类型和主人权限 |
| Work 启动、停止、重启、功能开关与彩蛋偏好 | 任务与设备 | `desktop_work` 检查核心、设备及进程状态。连接后通过 `settings.sync` 由主人修改工作端功能，核对设备回执。本机进程控制与助手侧彩蛋偏好独立 |
| 市场审核列表、分析、适配、草稿、批准、拒绝、撤销隔离、工具与会话范围、反馈与方案操作 | 插件中心 | `pluginAction` 复核包摘要。桌面宿主可离线查看，续装需要核心，隔离已装插件先停核心。反馈可能涉及源码，见[插件审核](../OPERATIONS.md#反馈插件问题) |
| Bilibili 账号、扫码与功能检查 | 账号与功能 | 主人扫码，主人和全局管理员可手动核验，每人五分钟内五次。所有面板用户只读脱敏结果。自动检查间隔一小时。跨进程锁保护 `private/bili-health.json` 的缓存与限额。`POST /ffa-bilibili/api/account` 仅允许 `action`，由 `bili-account.mjs` 保管扫码会话。`desktop_controls.py bili-account` 校验实例和绑定账号，直接更新 BiliWhale 的专用凭据，页面不接收 Cookie |
| 本人兴趣开关、增删 | 活动日程 → 每日推荐 | `mine` 仅修改本人主题 |
| 自主探索、每日推荐、日总结、时区、时段、配额、渠道及授权期限 | 活动日程 | `schedule`、`daily-recommendation`、`policy` 走现有主人会话及平台验证 |
| 模式、回复限制和指定作者 | 互动策略 | `interaction`、`reply-policy` 复用核心授权 |

界面和后续变更遵循[管理界面规范](../../DESIGN.md)。

### 独立服务协议

- `POST /login` 接收 JSON 字段 `password`，成功写入 HttpOnly、SameSite=Strict 会话 Cookie。`POST /logout` 注销。只读角色可查健康概要、全局功能开关、B 站脱敏检查和自己的设备。聊天口令绑定的身份由核心复核，修改范围按角色和目标校验。固定口令不创建聊天账号。
- `GET /ffa-bilibili/api/settings` 按权限返回共享状态或专属视图。主人模式附带 `panel`，包括别名、角色、宿主类型、能力、设置修订号、快照时间与近期操作。超过 25 秒的核心快照不能用于提交设置。离线时核对宿主，避免把面板可达当成核心在线。
- 同路径 POST 使用 `{section,action,values}`。独立客户端附带 `X-FFA-Instance`（按 encodeURIComponent 编码）、`X-FFA-ID`（32 位小写十六进制）和 `If-Match`（读取到的修订号）。`host` 单独校验，其他动作通过 [动作表](../../panel/actions.json)和 [SettingsRequest](../../src/fat_fish/external_platform/dsh_bili_settings.py) 校验。异步提交后按 ID 核对 `result` 与新的设置快照，`GET /operations/<id>` 查询记录。冲突或未决结果先重新读取，避免用新 ID 自动重试。
- Linux 服务控制仅对已部署的用户级 systemd 单元生效。配置 `unit` 为 `fat-fish-core.service` 或 `fat-fish-core@<实例>.service`，实例名只用小写英文字母、数字、下划线或连字符。只执行 `systemctl --user --no-ask-password` 的状态、启动、关闭和重启。面板自身独立运行。仅配置 unit 时限于服务控制。通过 [Linux 安装脚本](../../Linux/README.md)绑定受管 Python 和控制程序后，管理员可以查看资源、选择平台、审核插件和执行停机维护。运行中更改平台需明确重启。宿主不调用 Windows 控制台。尚未绑定主人的实例仅发布运行状态与功能摘要，聊天偏好和记忆保持锁定。

### 两端一致性与离线维护

- 新版 DSH 在原宿主认证之外，使用每页随机的 `X-FFA-View` 关联私有回执。写入携带上次读到的 `If-Match`。旧版无页面标识的请求保留普通动作兼容，不能发起个人记忆查询。独立服务用管理会话绑定回执。只有已核实的主人私聊作用域才能读取本人记忆，临时更正标识绑定作用域和修订。
- `group` 与 `task` 动作要求平台绑定、主体和目标会话匹配。群操作再次核对管理权限，任务取消复用工作端控制入口。投影不返回任务原文和文件路径。
- 宿主维护要求 `maintenance.revision`。模型引用只允许已启用且 ID 唯一的聊天提供商。宿主读取系统内存和实例卷可用量，插件数量仅表示本机目录中有入口文件的插件。日志仅返回有限窗口中的错误及警告计数。
- 备份保存到实例同级、按实例路径派生的受保护目录。只列最近十份，恢复验证不覆盖当前实例。版本切换前重新验证备份、兼容性和目标摘要。管理员在实例私有目录预置 `release-upgrade.json`，以 `name` 指定当前发行目录的同级目录名，以 `sha256` 锁定其 `payload-manifest.json`。回滚使用已有 `previous-release.json`。不能从浏览器提交路径、上传发行包或调用任意命令。

### AstrBot 接入约定

现有 [插件入口](../../plugins/fat_fish_core/main.py)通过 `context.register_web_api` 注册只读 `/fat_fish_core/status`。[启动视图](../../plugins/fat_fish_core/views/launcher/launcher.js)可用于核对状态请求。以下是预留约定，当前未开放嵌入管理写操作。

1. 未来由 `plugins/fat_fish_core/views/management/index.html` 承载同一组件，通过 `window.AstrBotPluginView.ready` 协商接口版本、语言、主题、实例与能力。相对地址加载静态资源，宿主适配器将 `apiGet`、`apiPost` 包装成共享请求层需要的响应。
2. 宿主负责登录，管理服务独立核验实例范围和动作权限。不得把 AstrBot 会话、聊天主人或平台凭据直接当作管理口令。宿主不能验证管理权限、版本不兼容或缺少对应能力时只展示可核验状态和独立入口提示。
3. 卸载时取消轮询和在途请求，移除主题监听，清除表单。切换实例须重新读取并核对操作结果。核心停机后的恢复仍通过独立面板或本机运维工具完成。

## 发布切换、备份与换机

`manage.activate` 在实例锁内执行发布切换。先验证目标发布和插件，要求原实例已停止，再记录事务状态、切换组件与更新实例引用。`recover_upgrade` 按已持久记录确定回到上一次可用状态或继续完成切换。`instance.backup` 在统一事务边界核查停机状态、软件指纹和受管文件。`instance.restore` 验证快照的清单和哈希，匹配当前格式与发行物，在目标目录建立一致的数据副本。记忆治理库、LivingMemory 数据及索引属于同一套备份。 [记忆存储](LIVING_MEMORY_RUNTIME.md#配置与数据库)

`migration.export` 在源实例暂停后取得快照，再由包模块生成加密归档。`migration.import_package` 验证归档、锁定依赖及恢复边界，在新位置校验并重建组件。身份及业务回执随允许的快照保留。B 站 Bot 登录、运行工具绝对路径和需要重新授权的活动在目标实例重新登记。导入错误时仍用管理入口恢复源端，确保同一机器人不会在两个实例同时运行。 [Windows 换机](../MIGRATION.md) · [日常运维](../OPERATIONS.md)

常规启动与升级要求当前版本的存储。已有实例若收到旧队列格式的明确诊断，先停机备份，然后用所选发布物的 `fat_fish_management/manage.py convert-queue --instance <目录>` 运行一次离线转换。该命令在实例锁内检查停机与升级状态，在单个事务里保留推荐占额和分享回执。

随后启动时校验转换后的布局并登记当前版本。需要从旧记忆引擎完成首次切换的实例使用独立的 `convert-memory --instance <目录> --release <发布目录>` 入口，保留当前账号设置，LivingMemory 从空库开始。 [队列转换](../../fat_fish_management/queue_upgrade.py) · [管理入口](../../fat_fish_management/manage.py)

### 手动发布审计与可选依赖回退

发布前可执行 `python -m fat_fish_management.audit_release --repo <仓库目录> --output <本地报告路径>` 检查当前工作区、暂存区及本地 Git 历史中的凭据格式、私有路径和运行载荷。已有的私有值清单可通过 `--secrets-file` 从本机单独提供。报告记录文件路径和命中类别，保存在本地。

安装过可选依赖且已关闭依赖这些组件的适配器和文档工具后，可执行 `python -m fat_fish_management.rollback_optional_dependencies --root <安装目录> --confirm-optional-features-disabled`。该命令在安装锁内停止实例，移除已验证的可选依赖扩展，核对 Core 必需依赖，并将安装记录切回 Core 配置。随后使用常规入口启动。应用发布版本回退使用 `ffa.py rollback`。

设置目录通过原生真实路径核对。按各平台路径规则比较，Windows 接受盘符或目录名大小写差异。目录结构和符号链接检查保持有效。

Linux 平台选择仅联动本实例 private/panel.json 同时登记的核心与 LLBot 单元。同一用户会话存在其他 QQ 服务时，不依赖文件名推断归属。签名线路为实例级可选设置，读取规则见 [LLBot 指南](../LLBOT.md)。

### 面板登录与分级数据

独立服务的 [HTTPS 入口](../../panel/access.mjs) 从实例私有目录读取配置和启用标记。来源与监听地址变更后需重新确认，公网登录只接受聊天签发的短时口令。[核心登录桥](../../src/fat_fish/gateway/panel_access.py) 在回环随机端口接收带随机密钥的单次请求，凭据与会话只在内存中保留，桥接描述文件为 `private/panel-link.json`。不得将该文件或其他私有凭据纳入公开发布物。口令消息跳过指令回顾和记忆采集，说明消息独立发送。每次访问都按当前绑定关系和角色重新核验，网页无法指定身份。成员请求由 [desktop_scope](../../src/fat_fish/gateway/desktop_scope.py) 构造专属结果，不能访问主人的设置通道、操作记录或账号接口。群管理的确认绑定会话、操作类型、具体群和目标。

[控制台代理](../../panel/console.mjs) 在本机或 SSH 入口使用独立回环地址，公网入口使用各自可选的 HTTPS 端口。仅主人可打开，聊天会话在控制台使用期间持续复核。公网代理兑换短时票据和访问普通资源均需匹配主面板的登录 Cookie，代理仅转发白名单请求头。公网主人可在 `/security` 提交 `proxies` 动作及两个代理端口，关闭的项传 `null`。变更须兑换同一主人 UUID 的新口令，预先监听成功后再写入配置和批准标记。部署与证书更新见[面板访问说明](../PANEL_ACCESS.md)。

### 连接与安全的边界

- [登录与设备](../../panel/security.mjs) 的 `/security` 按服务端会话过滤设备和操作。非主人仅能看到自己的设备，按核心确认的 UUID 在面板内计算同一身份的标记。公网会话只能注销公网设备。登录策略和公网配置仅限主人从本机操作。`private/panel-security.json` 保留最近 200 项安全记录，主人页面最多取 60 项，含来源地址与设备类别。备份时按私人数据处理。
- `private/panel-policy.json` 由面板写入，核心发码、核验时读取。核心按平台、机器人、实际绑定记录和角色核对授权。即使重新绑回同一 UUID，已失效的绑定也不能复活旧会话。QQ 在敏感操作前还需复查好友准入。管理员、成员通过专用快照与动作授权访问，B 站检查只返回各自可见的状态。
- `private/panel-https.json` 记录来源、监听和证书路径。`/access` 另行启用，`private/panel-public-enabled.json` 绑定来源、监听地址及可选代理端口。启动和热更新均核验有效期与主机名。公网独立校验 Host、Origin 和请求类型，使用 Secure、HttpOnly、SameSite=Strict 会话 Cookie。不要将回环 HTTP 入口代理到公网。
- [签发服务](../../Linux/panel_cert.py) 由[安装程序](../../Linux/install-panel-cert.sh)安装为系统服务。面板经权限受限的本机套接字提交地址和申请或续期动作。服务端验证目标、串行执行固定 Certbot 命令，续期只允许已选目标。私钥和证书在独立目录内通过同一代目录链接发布，面板无需管理员权限。系统服务的文件与运行环境必须由管理员控制。
- AstrBot 插件页使用沙箱框架，资源请求可能不带控制台 Cookie。代理依据已认证的视图元数据限定插件、页面与资源令牌，独立处理静态资源和桥接脚本。不要为修复样式而放宽控制台 API 的登录限制。回归时同时核对表情包管理器、记忆面板、失效会话和不同插件之间的隔离。
