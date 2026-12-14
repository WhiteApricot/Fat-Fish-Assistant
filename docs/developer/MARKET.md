# 肥鱼助手的市场插件管理

适用于固定版 AstrBot 4.29.3 和包含受管市场补丁的发行包。使用实例对应的锁定 Python 解释器，在项目根目录运行命令。以下 PowerShell 示例中，`$instance` 代表实例目录，`$package` 代表已解压、直接包含 metadata.yaml 与 main.py 的目录，`$id` 代表插件原生名称。

## 安装前后

在 AstrBot 市场、仓库或上传入口选择包。安装、替换、单项及批量更新共用暂存检查。插件目录按元数据的 name 创建，可能与市场 ID 和仓库名不同。原生启停、会话启用和配置仍在 AstrBot 中操作。已禁用的插件更新时保留禁用状态。卸载请保留配置和数据，市场入口不支持永久清除。随包组件通过受管发行升级，核心和旧入口不能由市场插件替换。

普通插件通过预检后进入原生加载。缺少账号、模型、Key 等业务配置时按插件说明配置。受管聊天入口仍会校验准入、会话、角色、插件启用和能力授权。参见[插件说明](PLUGINS.md)。**同进程第三方 Python 代码可以读取宿主对象和文件。预检与授权无法提供安全沙箱。** 来源不可信或无法独立验证的包请保持未安装状态。未经独立验证的第三方包不要装到保存真实凭据的实例。

## 审核与撤销

```powershell
python fat_fish_management/manage.py plugin-inspect --instance $instance --package $package
python fat_fish_management/manage.py plugin-list --instance $instance
```

检查会输出包摘要、运行依赖、锁定发行摘要、能力位置和命令别名建议。trial 为 not_run 表示没有执行插件。审核项包括后台任务、定时器、受管消息发送及部分原生 SDK 能力。例如 send_poke 可直接产生外部互动。先在无真实凭据、无真实发送出口的环境核查行为、停用、重载和权限，再决定是否启用。其他未识别的 SDK 外发、写宿主注册表、二进制扩展等冲突会直接拒绝，审批不能解除这些冲突。

需要审核的包，先停止实例。核对预检结果后将 proposal.sha256 填入 `$digest`，执行下列命令。重新启动并从原生市场安装相同的包。下载内容或发行摘要改变会使审批失效。重新审核前插件保持不可加载。

```powershell
python fat_fish_management/manage.py plugin-approve --instance $instance --package $package --sha256 $digest
```

审批只允许加载对应代码，不增加聊天、管理、工具或跨会话权限。需要撤销时停机运行 `plugin-revoke`，将已安装版本移出插件目录并撤销该 ID 的本机审核记录。配置与插件数据保留。原生卸载也会清理审核记录。

### 本机 DSH 提案接口

静态检查发现两个市场插件存在同名命令时，先尝试原生别名设置。只有已复现且原生设置无法解决时才使用命令命名空间方案。程序为字面量命令生成唯一候选 `插件名_原命令`。DSH 只需处理脱敏后的 proposal，无需上传配置或用户消息。当前提供本地 JSON 接口，未接入自动调用或远程审核服务。没有审核材料时不应用提案。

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

[事务](../../fat_fish_management/plugin_transaction.py)持有实例插件锁，通过准备日志、目录切换、原生加载和原子发布收据完成变更。启动、热导入、备份及恢复检查 [收据](../../fat_fish_management/plugin_inventory.py) 与逐文件摘要。代码目录除 Python 字节码缓存外应保持只读，插件数据使用 data/plugin_data。包内自写文件可能使再次校验失败。

[兼容规则](../../fat_fish_management/plugin_compatibility.py)检查元数据、宿主版本、依赖、部分字面量路由、命令与调用。标为测试依赖的段落不纳入运行锁，测试目录不用于判定初始化副作用。动态注册与间接调用可能漏检。[依赖解析](../../fat_fish_management/plugin_wheels.py)优先复用已满足要求的宿主依赖，缺失项可从实例 private/plugin-wheels 中读取经管理员核验的纯 Python wheel，安装在该包目录内。不会在线下载或执行构建脚本。没有合适 wheel、版本不兼容、模块冲突或需要二进制安装时中止。模块仍共用 Python 进程。审核与别名校验见[提案处理](../../fat_fish_management/plugin_overlay.py)。

回归入口为 [事务测试](../../tests/test_market_transaction.py)和[兼容测试](../../tests/test_plugin_compatibility.py)。合成样本不能替代真实市场插件的端到端验收。

### 桌面复核提示

市场安装遇到需审核的后台调用或别名冲突时，在 DSH 刷新肥鱼助手健康信息，展开最近一次插件复核请求。界面仅显示名称、包摘要、调用类型和别名数量。它只保存最近一次提示。完整核对和批准仍按上文的本机命令进行。审批后重试安装，包或发行版本改变须重新审核。静态检查直接拒绝的依赖及文件冲突请查看安装错误。
