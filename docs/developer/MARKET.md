# 肥鱼助手的市场插件管理

适用于固定版 AstrBot 4.29.3 和包含受管市场补丁的发行包。使用实例对应的锁定 Python 解释器，在项目根目录运行命令。以下 PowerShell 示例中，`$instance` 代表实例目录，`$package` 代表已解压、直接包含 metadata.yaml 与 main.py 的目录，`$id` 代表插件原生名称。

## 安装前后

在 AstrBot 市场、仓库或上传入口选择包。安装、替换、单项及批量更新共用暂存检查。插件目录按元数据的 name 创建，可能与市场 ID 和仓库名不同。原生启停、会话启用和配置仍在 AstrBot 中操作。已禁用的插件更新时保留禁用状态。停用、解绑和失败清理时，宿主按插件模块移除已登记的 Web API 回调。重新启用时由插件注册。默认卸载保留配置和数据。勾选删除选项时按插件收据限制清理范围，删除前请核对选项。随包组件通过受管发行升级，核心和旧入口不能由市场插件替换。

普通插件通过预检后进入原生加载。缺少账号、模型、Key 等业务配置时按插件说明配置。受管聊天入口仍会校验准入、会话、角色、插件启用和能力授权。参见[插件说明](PLUGINS.md)。**同进程第三方 Python 代码可以读取宿主对象和文件。预检与授权无法提供安全沙箱。** 来源不可信或无法独立验证的包请保持未安装状态。未经独立验证的第三方包不要装到保存真实凭据的实例。

## 审核与撤销

```powershell
python fat_fish_management/manage.py plugin-inspect --instance $instance --package $package
python fat_fish_management/manage.py plugin-list --instance $instance
```

检查会输出包摘要、运行依赖、锁定发行摘要、能力位置和命令别名建议。trial 为 not_run 表示没有执行插件。审核项包括后台任务、定时器、受管消息发送及部分原生 SDK 能力。例如 send_poke 可直接产生外部互动。先在无真实凭据、无真实发送出口的环境核查行为、停用、重载和权限，再决定是否启用。同时引用宿主控制台目录解析接口和文件写操作的模块会被保守拦截。其他未识别的 SDK 外发、写宿主注册表、插件自带的可执行文件等冲突会直接拒绝，审批不能解除这些冲突。

使用离线管理命令审批时先停止实例。核对预检结果后将 proposal.sha256 填入 `$digest`，执行下列命令。重新启动并从原生市场安装相同的包。下载内容或发行摘要改变会使审批失效。重新审核前插件保持不可加载。

```powershell
python fat_fish_management/manage.py plugin-approve --instance $instance --package $package --sha256 $digest
```

审批只允许加载对应代码，不增加聊天、管理、工具或跨会话权限。需要撤销时停机运行 `plugin-revoke`，将已安装版本移出插件目录并撤销该 ID 的本机审核记录。配置与插件数据保留。原生卸载也会清理审核记录。

### 本机 DSH 提案接口

**先判断冲突来自哪一层。** 原生插件之间的命令冲突由 AstrBot 指令管理解决，安装器不主动改名。包声明的标识、路由和依赖无法共存时保持阻止。未发现额外限制时直接执行原生流程。开发对照使用独立原生实例，部署时只读取本机受管收据、可见的实时命令注册和静态源码特征，不启动原生对照实例。

[方案选择器](../../fat_fish_management/plugin_adapter_plan.py)只允许从有宿主证据的候选中选择声明式调整。DeepSeek Harness 收到检查分类、调用计数和冲突数量，不接收源码或私聊记录。运行时不执行模型生成的代码。

- 原生命令已经改名且旧名已释放，静态收据仍有旧名时，采用实时注册名。缺少改名证据时不能按已经解决处理。
- 新插件独立指令仅与肥鱼助手自有指令重名时，保留原入口，为新指令分配最短可用数字后缀。跳过已有命令、别名和受管保留名，保持原有权限过滤器。
- 已验证的固定临时图片写入会破坏整包收据时，仅在相应插件模块中重定向到独立数据目录。[路径适配](../../fat_fish_management/plugin_storage_adapter.py)核对插件文件内容、模块身份和路径，不更改插件源码、全局文件 API 或已签名资源。多个调整同时命中时暂不自动组合。

安全审核独立于适配。普通静态复核只有在模型明确通过、能力已知且无改名时才自动继续。命令改名必须人工核验。硬性阻止项、与当前提案不一致的决定和无效适配方案不能直接批准。程序集、宿主或包摘要变化需重新核验。上述机制无法识别所有动态注册或第三方代码行为。

通过 `plugin-approve` 的 `--evidence` 参数传入本机核验记录路径。记录只接受 JSON 对象，字段 proposal 为本次预检原样输出的 proposal 对象，其余五个布尔字段 reproduced、native_settings_insufficient、isolated_pass、combined_pass 和 permissions_unchanged 对应已复现、原生设置不足、单插件通过、组合通过和权限未扩大。仅在实际完成对应核验后由管理员填写。程序只检查记录完整性与绑定关系，不能独立证明测试发生。禁止脚本、配置写入和任意自定义映射。只改原生 CommandFilter 的当前命令名，不写源码。新包优先重新走原生检查。

## 故障恢复

以下维护命令均需停机。根据实际问题选择其中一条。

```powershell
python fat_fish_management/manage.py recover-plugin --instance $instance
python fat_fish_management/manage.py plugin-rollback --instance $instance --plugin $id
python fat_fish_management/manage.py plugin-quarantine --instance $instance --plugin $id
python fat_fish_management/manage.py plugin-revoke --instance $instance --plugin $id
```

- recover-plugin 恢复中断事务的原程序与原生配置。若实例异常退出，还需按现有生命周期流程处理运行标记。
- plugin-rollback 切回上个本机程序及依赖版本，保留当前用户设置。先核对当前配置、数据格式与旧版兼容性。独立数据目录中的写入和外部操作不会自动回滚。
- plugin-quarantine 隔离启动失败或文件变化的插件。plugin-revoke 还会删除审批。
- 快照及核心升级保留已登记插件、收据和现有数据。以 .plugin-history- 开头的事务目录只留本机，跨机恢复后可能没有可回退的旧程序。迁往不支持市场的旧管理版本前应先隔离市场插件。

## 维护实现

AstrBot 4.29.3 负责仓库下载、ZIP 解包、元数据读取、版本检查、安装、覆盖替换、注册、加载失败时的原生恢复、启停与卸载。原生安装方法的函数体保持上游实现。单项和批量更新沿用 AstrBot 的仓库安装与覆盖替换流程，避免直接更新在检查前删掉原目录。默认保留用户数据，永久删除不经市场入口执行。

[受管事务](../../fat_fish_management/plugin_transaction.py)在原生操作前后校验来源、权限提案和[收据](../../fat_fish_management/plugin_inventory.py)。实例保留独立的配置和版本快照，支持进程中断恢复和手工回退。代码目录除 Python 缓存外应保持只读。插件数据请使用 data/plugin_data。

[暂存处理](../../fat_fish_management/plugin_normalize.py)仅在副本中丢弃 __pycache__ 下的 pyc，处理带 BOM 的 UTF-16 依赖清单，保留带空格或连字符的显示名并生成模块标识。原始 ZIP 和已安装插件不会被原地改写。标识冲突、原生二进制及不受支持的包仍会拒绝。

### 安装依赖

- 在运行中的原生管理器里调用 AstrBot 的 plan_missing_requirements_install。复用宿主版本，另行核对额外依赖、版本冲突和模块来源。只在明确标注的测试段或测试框架条目中排除测试依赖。
- 优先使用实例 private/plugin-wheels 缓存。普通安装缺少依赖时通过当前解释器的 [pip download](../../fat_fish_management/plugin_download.py) 从 PyPI 获取兼容的 wheel。缺失的传递依赖也逐项核对，禁止源码构建、任意外链和覆盖核心包。设置 PIP_NO_INDEX=1 可关闭下载。plugin-inspect 及 plugin-approve 始终离线。
- 原生安装器默认写入共享 Python 环境或桌面共享目录。肥鱼助手把通过检查的依赖放在插件目录内的 _ffa_wheels，依赖摘要进入收据。Python 进程仍然共享。依赖中的原生扩展须通过平台、ABI、文件路径和 RECORD 完整性检查，并经管理员单独复核。插件自带的二进制文件不享受此例外。超出限制的依赖、版本冲突和缺少 pip 的运行环境仍需人工处理。暂不支持任意私有镜像、系统库、浏览器安装及跨插件同名模块的不同版本。
- [静态检查](../../fat_fish_management/plugin_compatibility.py)识别部分能力和注册表写入，动态调用可能漏检。受管审核和别名处理见[本机提案](../../fat_fish_management/plugin_overlay.py)。

回归参考 [事务](../../tests/test_market_transaction.py)、[依赖](../../tests/test_plugin_download.py)、[规范化](../../tests/test_plugin_normalize.py)和[行为](../../tests/test_plugin_behavior.py)测试。

### 桌面复核与授权

1. 从 AstrBot 市场安装。若要求复核，在 DSH 的「设置 → 聊天 → 市场插件审核」刷新列表。核对插件来源、包摘要、调用位置和权限。可用 plugin-inspect 查看静态位置。遇到依赖或宿主冲突时先解决冲突，不能通过批准绕过。
2. 可选「用 DSH 分析」。只提交调用类型、数量和命令冲突数。分析不执行代码或签发批准。先在无生产凭据的实例复现，测试启停、重载、撤销、数据保留和跨会话权限。命令冲突按上面的五项要求核验，勾选声明代表管理员已完成核验。
3. 保持核心运行。批准后通过本地队列将暂存包交回原生管理器，重新校验来源、摘要、发行版本和授权。过期、撤权、包变化时停止续装。只有未能续装才需要手动重试。此流程允许核心运行期间审核待装版本。撤销新版批准不移除不同摘要的旧版。撤销已安装版本需先停机，再隔离，重启后核对收据与配置。
4. 工具授权单独管理。仅为已核验版本的主人私聊开放可识别的静态工具，动态工具不自动授权。原生启停、角色、当轮校验和显式会话规则仍然生效。换包后重新核验。后台主动外发、管理员和群参与授权保持独立。

桌面控制入口见 [plugin_review.py](../../fat_fish_management/plugin_review.py)，回归见 [复核](../../tests/test_plugin_review.py) 与 [原生依赖](../../tests/test_plugin_native_wheels.py)。验收报告应分列原生暂存、直接通过、需复核、阻断、实际加载和行为测试，不把静态结果计作安装成功。
