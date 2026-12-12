# 安装、启动与数据恢复的实现

排查启动问题时，先确定故障发生在哪个进程。桌面脚本收集参数并显示进度，[controller.py](../../fat_fish_management/controller.py) 解析命令，[manage.py](../../fat_fish_management/manage.py) 检查实例和发行物，[run_chat.py](../../fat_fish_management/run_chat.py) 启动聊天宿主。

如果命令已成功启动宿主，但 QQ 仍未连接，继续查[连接状态](../../fat_fish_management/connection_health.py)中的账号和认证信息。安装进度、宿主进程、管理页响应和平台连接分别反映不同阶段。

## 入口与文件归属

Windows 的安装、启动和换机 CMD 通过 `scripts/desktop/Invoke-Desktop.ps1` 收集交互输入。`Fat-Fish-Assistant.ps1` 调用 Python 管理入口 `ffa.py`。管理命令由 `fat_fish_management.controller` 解析，输出包含退出状态、进度或结构化结果。交互密钥通过 stdin 传入。

安装根目录保存组件和实例登记，每个实例分别保存 `instance.json`、发行物引用、私有配置、数据和日志。双击入口读取当前用户登记，组件进程继续由各自的管理入口检查。

### 安装身份、依赖和实例初始化

`controller.owned_root` 与 `state` 核对受管安装身份和状态。安装、安装修复及换机由安装锁协调。`dependencies` 按包锁和外部源码清单取得依赖并应用具有前后哈希的固定补丁。`instance.initialize` 按锁定发布物创建实例、受管插件选项和原生人格。`seal_release` 和 `verify_release` 核验发布文件清单，`verify_plugins` 检查实例中的受管插件。安装修复先比较源版本、补丁和依赖指纹，再走受管切换流程。环境不匹配时返回问题与退出码。

### 桌面进程的输入与输出

桌面和命令行通过 `Invoke-FfaManagedProcess` 采用同一套 Windows 参数规则。交互凭据以 JSON 从 stdin 发送，stdout 保留完整结果，stderr 可逐行接收状态，主进程读取真实退出码。桌面安装通过 stderr 的版本 1 安装阶段事件更新五步进度。普通命令行输出可读进度。

从 PATH 自动选择 Python 和安装引导共用解释器探测。显式指定解释器时，检查命令报告 Python 版本，安装由依赖部署流程核对实际环境。 [进程入口](../../scripts/desktop/Invoke-ManagedProcess.ps1) · [解释器检查](../../scripts/build/Test-ManagedPython.ps1) · [安装进度](../../fat_fish_management/install_progress.py)

## 生命周期

1. `manage.prepare_start` 从实例状态选择已校验的发布物。实例锁内检查是否已停止、是否有未完成升级或换机，以及已有进程是否属于该实例。Linux 服务通过同一受管校验边界启动。
2. `run_chat.py` 在运行中的 Python 循环预加载所需平台 SDK，启用受管 SQLite，再启动 AstrBot。原生管理页、QQ 与飞书连接、LivingMemory 和独立后台任务分别报告就绪。管理页已启动只能证明管理入口可响应，QQ 需要真实的已鉴权连接及账号匹配。
3. 停止先通知宿主，让网关停止接受新工作，并等待调度器、工具进程、记忆工作线程和数据库完成收尾。旧运行标记存在时，`recover_stale` 校验 PID 和实例归属，确认旧进程退出后验证数据完整性，才允许恢复启动。

`controller.daily_start` 复用实例归属和当前运行状态。Windows 的桌面选择限制本次启动的组件及平台。SnowLuma 使用登记的官方 Launcher 和 WebUI。DeepSeek Harness 管理插件的只读健康视图将宿主快照与本机进程对应后展示。 [桌面设置](../OPERATIONS.md#deepseek-harness-桌面管理) · [平台状态](ARCHITECTURE.md#deepseek-harness-桌面管理)

## DeepSeek Harness 设置通道

`BiliSettingsMailbox` 使用受管实例的私有目录。桌面服务写入 `request.json`，内容有请求 ID、设置页、操作、位置参数和创建时间。`SettingsRequest.parse` 校验白名单、参数长度和值类型，并将授权时间转换成所选时区的带偏移时间。请求超过 30 秒、文件过大、目录不属于受管边界或文件不是普通文件时会拒绝。

Core 通过原子重命名领取到 `processing.json`，查找当前可用的主人会话，再进入与聊天命令共用的授权和设置逻辑。结果原子写入 `result.json`，客户端用同一 ID 关联。进程中断留下 `processing.json` 时，下一次领取会报告前一请求结果不确定，客户端先读取 `state.json`。

状态文件只提供设置投影和健康信息。BiliWhale 登录与平台凭据由各自的原生存储持有。 [请求实现](../../src/fat_fish/external_platform/dsh_bili_settings.py) · [桌面插件设置](../../examples/dsh/ffa-bilibili-settings/README.md)

## 发布切换、备份与换机

`manage.activate` 在实例锁内执行发布切换。先验证目标发布和插件，要求原实例已停止，再记录事务状态、切换组件与更新实例引用。`recover_upgrade` 按已持久记录确定回到上一次可用状态或继续完成切换。`instance.backup` 在统一事务边界核查停机状态、软件指纹和受管文件。`instance.restore` 验证快照的清单和哈希，匹配当前格式与发行物，在目标目录建立一致的数据副本。记忆治理库、LivingMemory 数据及索引属于同一套备份。 [记忆存储](LIVING_MEMORY_RUNTIME.md#配置与数据库)

`migration.export` 在源实例暂停后取得快照，再由包模块生成加密归档。`migration.import_package` 验证归档、锁定依赖及恢复边界，在新位置校验并重建组件。身份及业务回执随允许的快照保留。B 站 Bot 登录、运行工具绝对路径和需要重新授权的活动在目标实例重新登记。导入错误时仍用管理入口恢复源端，确保同一机器人不会在两个实例同时运行。 [Windows 换机](../MIGRATION.md) · [日常运维](../OPERATIONS.md)

常规启动与升级要求当前版本的存储。已有实例若收到旧队列格式的明确诊断，先停机备份，然后用所选发布物的 `fat_fish_management/manage.py convert-queue --instance <目录>` 运行一次离线转换。该命令在实例锁内检查停机与升级状态，在单个事务里保留推荐占额和分享回执。

随后启动时校验转换后的布局并登记当前版本。需要从旧记忆引擎完成首次切换的实例使用独立的 `convert-memory --instance <目录> --release <发布目录>` 入口，保留当前账号设置，LivingMemory 从空库开始。 [队列转换](../../fat_fish_management/queue_upgrade.py) · [管理入口](../../fat_fish_management/manage.py)

### 手动发布审计与可选依赖回退

发布前可执行 `python -m fat_fish_management.audit_release --repo <仓库目录> --output <本地报告路径>` 检查当前工作区、暂存区及本地 Git 历史中的凭据格式、私有路径和运行载荷。已有的私有值清单可通过 `--secrets-file` 从本机单独提供。报告记录文件路径和命中类别，保存在本地。

安装过可选依赖且已关闭依赖这些组件的适配器和文档工具后，可执行 `python -m fat_fish_management.rollback_optional_dependencies --root <安装目录> --confirm-optional-features-disabled`。该命令在安装锁内停止实例，移除已验证的可选依赖扩展，核对 Core 必需依赖，并将安装记录切回 Core 配置。随后使用常规入口启动。应用发布版本回退使用 `ffa.py rollback`。
