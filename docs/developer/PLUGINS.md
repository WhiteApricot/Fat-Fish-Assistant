# AstrBot 插件兼容性

AstrBot 发现并加载插件，在初始化、消息处理和卸载时调用对应入口。仓库中的一个插件 fat_fish_core 通过四个模块把宿主事件接到 FFA 的业务模块。

| 插件入口 | 处理内容 |
| --- | --- |
| [Guard](../../plugins/fat_fish_core/main.py) | 在模型请求阶段加入当前会话获准使用的上下文 |
| [Forwards](../../src/fat_fish/integrations/core/forwards.py) | 协调合并转发桥与消息收集插件的生命周期 |
| [Health](../../src/fat_fish/integrations/core/health.py) | 识别实例并启动后台监测，将运行状态写入 `private/runtime-health.json` |
| [Reminders](../../src/fat_fish/integrations/core/reminders.py) | 打开 reminders.sqlite3 并向宿主调度器注册每 5 秒执行一次的检查任务 |

## 发行物如何组装插件

构建时直接复制上述插件，再按[来源清单](../../manifests/sources.json)取得锁定版本的 `astrbot_plugin_continuous_message`、`meme_manager` 和 `astrbot_plugin_livingmemory`。构建程序校验下载摘要、应用补丁，另行打包独立决策代码。发行清单记录文件摘要，供实例后续核验。

受管启动、诊断、迁移和备份会依据发行清单检查实例插件。允许修改的配置有明确清单，随包安装的插件源码须与锁定摘要一致。Dashboard 能够安装的普通 AstrBot 插件可能被判定为未管理代码，不能据此确认其可在受管 FFA 运行。

### 引入第三方插件

联网搜梗、游戏资讯播报等扩展要进入正式发行，需要登记依赖和来源，必要时适配 FFA 的工具、定时投递和授权入口，并验证平台差异、异常重试及升级。个人插件只放在外部本机目录和独立实验实例中，对正式实例继续执行原有完整性校验。

### 向一个会话开放原生事件

市场安装由管理服务校验并保存实例收据。独立验证后，再授权额外能力。新增插件的消息处理范围保存在实例的 `private/ffa-native-plugins.json`。缺失文件时保持四个随包插件与内置插件的处理范围。下例只允许一个群的一条会话线程使用示例插件，示例 ID 要替换成该实例实际的字符串标识。

```json
{
  "plugins": {
    "example": [
      {
        "platform": "qq",
        "instance": "test",
        "bot": "900",
        "kind": "group",
        "peer": "42",
        "thread": "42",
        "commands": ["example"],
        "admin": false,
        "participate": false,
        "tools": []
      }
    ]
  }
}
```

- 插件名来自原生元数据。平台为 `qq` 或 `lark`，`instance` 是平台实例，`bot` 是机器人账号，`kind` 是 `group` 或 `private`，`peer` 是群或私聊对端，`thread` 为原生会话 ID。六项必须同时精确匹配，重复匹配不授权。宿主禁用、会话禁用和肥鱼助手的身份检查仍然有效。
- 每一行都允许该插件收到该会话中正常进入流水线的消息。仅给可信插件开放。配置不限制任意 Python 代码、独立联网、平台 SDK、插件启动或后台任务。禁止把未经审查的插件放进生产实例。
- `commands` 的字符串列表向获准的会话成员开放列出的原生斜杠命令。别名单独列出，命令组名称会覆盖整组，需核对所有子命令。设为 `true` 时仅对全局管理员及主人开放该插件全部命令。原生命令过滤器仍可进一步限制。肥鱼助手保留指令优先，转发材料和改写后的自然语言不作为原生指令。
- `admin` 仅让已核验的全局管理员和主人在该插件的消息过滤与处理函数内取得管理员角色。其他插件及模型请求不继承该角色。群管理员不会因此升级。
- `participate` 允许插件接管智能插话群中可参与的非 @ 消息。插件没有请求回复时保持沉默。只给一个负责群聊的插件开启此项。停用插件或移除授权后，后续消息恢复既有判断。仅 @ 群不会因该配置开放未提及消息。
- `tools` 列出可在已授权的普通模型请求中使用的插件工具名，仍受原生工具权限和当轮检查约束。只开放已审查的无副作用操作。主动投递另需受信任务和精确目标授权。

变更时原子替换授权文件。撤销授权后不要复用在途事件。用 [事件回归](../../tests/test_native_plugin_events.py) 检查指令冲突、角色作用域和群聊行为，在固定宿主环境验证真实过滤器。实现入口见[原生授权](../../src/fat_fish/permissions/native_plugins.py)和[平台网关](../../src/fat_fish/gateway/platform_gateway.py)。

### 受管可选包

构建者在来源清单登记唯一的 ASCII 标识符、固定提交、下载地址、文件名、解包前缀、许可、归档摘要和 `plugins/<标识符>` 目标，设置 `optional_plugin` 为布尔值 true。显式将标识符加入传给 [build_release](../../fat_fish_management/dependencies.py) 的插件列表，并保留需要的默认项。未选中的可选包不会进入发行。先在隔离环境验证依赖、清洁安装、重载和移除，保留上游摘要。Windows 聊天入口启动前也会按清单检查插件。新增授权不改变代码完整性要求。

在模型请求的最后一个钩子后，[工具校验](../../src/fat_fish/commands/native_tools.py) 再次检查工具实例、注册来源和本轮授权。执行时复查插件状态、原生权限、会话和撤销情况。模拟的 QQ、飞书事件不继承已结束轮次的工具权限。权限与投递检查只覆盖受管入口，未经评审的代码仍须隔离。

### 合并转发桥的加载顺序

合并转发桥在受管消息收集插件就绪后注册，并在收集插件卸载时撤下。两者的目录发现顺序不影响桥接。依赖未启用时，普通聊天继续，合并转发仍受原有处理能力与授权限制。

LivingMemory 的适配和生命周期见[记忆运行接口](LIVING_MEMORY_RUNTIME.md)。平台地址、账号和消息传输见 [Provider 接口](PROVIDER.md)。


### 实例内安装与迁移

通过 AstrBot 市场安装的包按实例保存在 data/plugins。管理端在加载前核对 private/plugin-inventory.json、来源、文件和依赖。有冲突时查看预检结果，按提示在隔离副本复核。额外授权必须携带与收据 sha256 相同的 plugin_sha256，升级后重新核验。审核和回调授权不能隔离同进程 Python 代码，只安装可信来源。卸载保留插件数据。

旧实例升级保留 data/plugin_data/fat_fish_reminders 和原任务标识，转发、提醒沿用历史停用状态。健康检查请使用 DSH。AstrBot 插件列表和详情隐藏核心登录页，桌面入口仍使用短时凭据。请通过受管发行切换，避免新旧插件同时运行。

[市场安装、审核与回滚操作](MARKET.md)
