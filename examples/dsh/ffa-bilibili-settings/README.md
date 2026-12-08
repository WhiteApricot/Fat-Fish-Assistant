# FFA 的 DeepSeek Harness Bilibili 设置插件

本插件在 DeepSeek Harness 桌面端添加「设置 → Bilibili」和「设置 → 聊天」。页面读取在用 FFA 实例的设置回执，并通过受控本机文件通道提交变更。确认、定时任务、互动权限和操作账本由 FFA Core 管理，设置页与 QQ／飞书的 /bili 命令共用同一份状态。

## 本机配置

1. 在要管理的实例私有目录创建 private/ffa-dsh-bili-settings，只允许 FFA 和 DeepSeek Harness 桌面的本机操作者读写。下次启动 FFA 时加载此通道。可以删除空目录并重启 FFA 关闭该通道。
2. 将本目录复制到固定的本机开发或插件目录。把 FFA_DSH_BILI_SETTINGS_DIR 设置为步骤 1 的绝对路径，或在插件副本创建 local-instance.json，内容为 {"directory":"<实例的绝对路径>/private/ffa-dsh-bili-settings"}。本机文件无需提交代码仓库。
3. 通过已安装的 DeepSeek Harness CLI 运行 dsh plugin --profile desktop add "link:<插件副本的绝对路径>"。重新打开 DeepSeek Harness 桌面后进入「Bilibili」管理账号和互动，或进入「聊天」修改全局聊天及肥鱼助手的自主兴趣。
4. 如需在本页扫码或手动导入 Cookie，保留当前已审核的 BiliWhale 认证入口插件。两块界面使用同一份 Bot 凭据及 UID 复核。凭据由原认证入口写入，不进入本设置通道。

## 操作

首次使用需在用 FFA 能核实主人 QQ 或飞书私聊。若启动后显示没有可用的主人会话，可在已绑定的主人私聊发一条消息，然后刷新设置页。

「设置 → Bilibili」页面分为账号、兴趣、日程和互动。主人推荐兴趣在「Bilibili → 兴趣」，肥鱼助手的自主兴趣在「设置 → 聊天」。日程页可安排探索、推荐与日总结，已保存的日程会回显。新日程默认使用桌面系统时区，日期用日历选择，小时和分钟用下拉菜单选择。时区可单独调整。推荐渠道不通时保留原收件者和所选渠道。定点日总结的开放时间为配置时间开始后的五分钟，受授权期限和所在日期限制。日总结可按较长周期运行，活动授权支持永久有效或指定到期日期。「Bilibili → 互动」可设置自动回复的作者范围和陌生人额度。联系人权限位于「Bilibili → 账号」。普通聊天与手动发布仍在原会话按既有权限和确认方式进行。

顶部状态定期读取 Core 汇报。读取超时或状态暂不可用时，页面会显示原因并自动重试，也可点「刷新设置状态」。上一条设置仍待处理时，页面暂停提交新设置。配置回执超时后先检查当前值再决定是否重发。实例能力区显示部署层许可，配置页无权自行授予缺少的部署能力。

通用健康检查位于「设置 → 聊天」底部，展示核心、聊天平台、任务环境和 SnowLuma 的运行状态。Bilibili 健康检查位于「设置 → Bilibili → 账号」底部，展示 Bot 登录文件和设备字段、BiliWhale、Node、数据目录、FFmpeg、近期私信回执和深度阅读环境。「刷新状态」仅读取运行状态。接口读取失败时可查看带时间标记的上次结果（如有）。更新本插件后须从系统托盘完全退出 DeepSeek Harness 再打开。仅返回设置但缺少健康字段表示旧的插件服务仍在运行。

「聊天」的启停和重启、AstrBot 与 SnowLuma 按钮需要在本机实例绑定文件加入 python（受管 Python 的绝对路径）、controls（本版本 fat_fish_management/desktop_controls.py 的绝对路径），并可选填写 snowlumaPort（默认为 5099）和 snowlumaRoot（登记了 SnowLuma 的肥鱼助手安装目录）。保存了启动记录时优先用其中的端口；配置安装目录后，按钮可以在打开前启动 SnowLuma。Core 离线时仍可提交启动请求。配置 QQ 和 SnowLuma 后，启动会先确保 SnowLuma 管理页可用。核心就绪后若 QQ 尚未连接，会打开 SnowLuma 管理页。Windows 若保留了配置的 AstrBot 管理端口，启动前会明确提示端口不可绑定。AstrBot 凭据由现有系统凭据管理器读取。

在其它 Windows 安装中，可用受管 Python 执行 `fat_fish_management/desktop_controls.py snowluma-credential --instance <实例目录>` 并在本机提示中输入一次官方管理页密码。Windows 加密保存后，DeepSeek Harness 可尝试自动填写。额外验证由官方登录页处理。
