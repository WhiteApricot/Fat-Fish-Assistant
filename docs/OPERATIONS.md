# 运维与恢复

Windows 用户从源码根目录的 CMD 入口管理肥鱼助手。向导会识别已登记的安装目录。[快速开始](QUICK_START.md)

| 场景 | 操作 |
| --- | --- |
| 日常运行 | 双击 **Start-Fat-Fish-Assistant.cmd**。已运行的受管服务会复用，未安装的可选组件会跳过。关闭窗口或按 Ctrl+C 停止肥鱼助手。 |
| 更新或修复 | 从更新后的源码运行 **Install-Fat-Fish-Assistant.cmd**，选择修复并使用原受管理安装目录。可复用已校验的依赖，保留身份、聊天、记忆、设置与模型凭据。依赖或上游改变时，按向导所示的兼容要求处理。 |
| 启动或接入失败 | 保留报错窗口，按[故障排查](TROUBLESHOOTING.md)定位失败步骤。 |
| 换机 | 使用 **Migrate-Fat-Fish-Assistant.cmd**。确认目标完成验证前，源实例保持暂停。[迁移](MIGRATION.md) |

## 更新失败后回滚

若实例已有可用的上一版受管发布，可在源码根目录打开 Windows PowerShell。确认安装目录后，先停止肥鱼助手，再运行回滚命令。将示例路径换成自己的安装根目录。

```powershell
.\Fat-Fish-Assistant.ps1 stop -Root 'C:\FFA'
.\Fat-Fish-Assistant.ps1 rollback -Root 'C:\FFA'
```

两条命令应分别返回成功后再继续。回滚切换程序发布，聊天与记忆仍使用原实例数据。若没有上一版发布或命令报错，保留数据与日志。成功后用对应发布的启动入口重新启动，并发一条私聊消息验证收发。日志保存在安装目录，分享前清除账号、令牌、消息与本机路径。[故障排查](TROUBLESHOOTING.md) · [数据与隐私](DATA_AND_PRIVACY.md)

## 打开 AstrBot 设置

启动脚本会尝试打开 AstrBot Dashboard，用户名为 `astrbot`。Windows 使用当前用户的凭据保护密码。换电脑、换 Windows 用户或更改 Dashboard 密码后，若自动登录失败，按提示在隐藏输入框输入当前密码。登录成功后会更新本机保存的凭据。启用二次验证时仍需在 Dashboard 验证。

## 持久性设置

默认使用 `balanced`，兼顾写入速度与持久性。操作系统崩溃或断电时，近期已提交的数据可能丢失。需要更强的持久性时，可在启动宿主的环境设置 `FFA_CLAIM_DURABILITY=strict`，然后正常重启。切换前先做备份。 [配置与恢复](MEMORY_OPERATIONS.md)

## 恢复 B 站任务

恢复冷备份到新实例后，Bilibili 保持停用，须重新登记目标机的 Bot 登录和任务环境。旧审批退回草稿，待对账回执和普通读任务继续保留。DeepSeek Harness 与媒体临时工作区不进入备份。重新启用 B 站互动和发布前，请先核对快照之后的操作，再从当前实例重新授权。

## DeepSeek Harness 桌面管理

在 DeepSeek Harness 打开「设置 → 聊天」，可以管理当前实例。

- 选择「启动」「重启」或「关闭」后直接执行。日常也可继续双击启动脚本。
- 点击「打开 AstrBot 设置」或「打开 SnowLuma 设置」。本机已保存登录信息时会尝试自动登录。如仍看到登录表单或需要验证，请在官方界面完成。已配置的 SnowLuma 服务如果没有运行，打开时会先启动。
- 在 QQ 和飞书的名单中可以查找群号、账号及已能识别的名称。添加和移除直接保存。设置单个群或私聊，请进入对应会话。

在「设置 → Bilibili」配置探索、推荐和周期总结时，可选「永久有效」或指定到期日期。任一方式都可随时关闭。

### 选择启动平台

在「聊天」的「服务与控制台」勾选 QQ、飞书、Bilibili，再点击「启动所选」或「重启所选」。也可点击「仅启动」某个平台。切换组合时会协调重启同一个核心。全部取消勾选可仅运行核心。勾选项随应用启动保存，保留各平台原配置和身份绑定。启用 QQ 会一起启动 SnowLuma。SnowLuma 已退出时，点击「后台启动 SnowLuma」即可单独恢复。SnowLuma 后台运行，无需保持终端或设置页打开。

### 查看健康状态

在「聊天 → Work APP」可以启动、关闭或重启已配对的本机 Worker。关闭后，聊天服务仍能继续使用。改过本机配置后，等待电脑任务结束再重启后台。设备离线时先按[配置说明](WORK_WINDOWS.md#从-deepseek-harness-启动)检查程序目录与状态目录。彩蛋总开关会保留分项设置，爱心与烟花共用「动画」开关。

健康检查位于「聊天」设置页底部及「Bilibili → 账号」栏底部。「聊天」检查核心、各聊天平台和 Work APP。「Bilibili」检查独立登录文件、工具依赖、数据目录、FFmpeg、近期私信回执及深度阅读环境。点击「刷新状态」并查看检查时间。若显示连接中断，页面会标出上次结果。

页面分别显示肥鱼助手核心、QQ、飞书、Bilibili、DeepSeek Harness 任务环境和 SnowLuma 控制台的状态。「待确认」时可以查看对应说明。Bilibili 的健康状态参考近期账号检查，主人的日常 B 站私信约每 5 分钟查收一次。DeepSeek Harness 任务环境状态参考本次运行检查，探索结果以实际任务回执为准。普通 QQ、飞书聊天可在独立任务环境停用时继续使用。需要确认实际收发时，请在对应平台使用自己的账号发一条测试私聊。 [故障排查](TROUBLESHOOTING.md#deepseek-harness-桌面设置未就绪)

### 任务环境与 Linux 接入

Windows 安装使用本机媒体工具。自动探索使用受支持的官方 Windows 版 DeepSeek Harness，安装并完成任务环境登记后，肥鱼助手会在启动时检查可用性。Linux 服务端使用 Linux 版的任务环境和媒体工具。 [任务环境配置](developer/BACKGROUND_RUNTIME.md)

Linux 上如需接入 QQ，可运行官方 Linux 版 SnowLuma，把 OneBot 反向连接地址和访问令牌配置为当前肥鱼助手实例的值。SnowLuma 管理、登录和 QQ 接入在 Linux 版 WebUI 里完成。 [SnowLuma 官方发行](https://github.com/SnowLuma/SnowLuma/releases)
