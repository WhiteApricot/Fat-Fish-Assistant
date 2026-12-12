# AstrBot 插件兼容性

AstrBot 发现并加载插件，在初始化、消息处理和卸载时调用对应入口。仓库中的四个插件把宿主事件接到 FFA 的业务模块。

| 插件入口 | 处理内容 |
| --- | --- |
| [Guard](../../plugins/fat_fish_guard/main.py) | 在模型请求阶段加入当前会话获准使用的上下文 |
| [Forwards](../../plugins/fat_fish_forwards/main.py) | 协调合并转发桥与消息收集插件的生命周期 |
| [Health](../../plugins/fat_fish_health/main.py) | 识别实例并启动后台监测，将运行状态写入 `private/runtime-health.json` |
| [Reminders](../../plugins/fat_fish_reminders/main.py) | 打开 reminders.sqlite3 并向宿主调度器注册每 5 秒执行一次的检查任务 |

## 发行物如何组装插件

构建时直接复制上述插件，再按[来源清单](../../manifests/sources.json)取得锁定版本的 `astrbot_plugin_continuous_message`、`meme_manager` 和 `astrbot_plugin_livingmemory`。构建程序校验下载摘要、应用补丁，另行打包独立决策代码。发行清单记录文件摘要，供实例后续核验。

受管启动、诊断、迁移和备份会依据发行清单检查实例插件。允许修改的配置有明确清单，随包安装的插件源码须与锁定摘要一致。Dashboard 能够安装的普通 AstrBot 插件可能被判定为未管理代码，不能据此确认其可在受管 FFA 运行。

### 引入第三方插件

联网搜梗、游戏资讯播报等扩展要进入正式发行，需要登记依赖和来源，必要时适配 FFA 的工具、定时投递和授权入口，并验证平台差异、异常重试及升级。个人插件只放在外部本机目录和独立实验实例中，对正式实例继续执行原有完整性校验。

### 合并转发桥的加载顺序

合并转发桥在受管消息收集插件就绪后注册，并在收集插件卸载时撤下。两者的目录发现顺序不影响桥接。依赖未启用时，普通聊天继续，合并转发仍受原有处理能力与授权限制。

LivingMemory 的适配和生命周期见[记忆运行接口](LIVING_MEMORY_RUNTIME.md)。平台地址、账号和消息传输见 [Provider 接口](PROVIDER.md)。
