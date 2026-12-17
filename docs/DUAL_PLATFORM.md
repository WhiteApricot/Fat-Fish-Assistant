# 双平台运行

按 [QQ 接入](SNOWLUMA_WINDOWS.md)和[飞书接入](LARK.md)把两个平台连到同一套肥鱼助手。检查 `instance/private/ffa-communication.json` 的 `providers` 数组，应分别有 `qq` 和 `lark` 记录，各用自己的平台实例 ID。平台登录凭据在 AstrBot 对应适配器里设置。

## 共享与作用域

1. 在已有身份的机器人私聊发送 `/invite`。
2. 切换到另一个平台，用自己的账号私聊机器人，发送 `/link 邀请码`。将「邀请码」替换成刚收到的值。
3. 收到成功回执后，在两个私聊分别发送 `/role`。若已启用记忆，用 `/memory search 关键词` 查询一条已有记录。

绑定后共享个人记忆、偏好和全局角色。群准入、群管理员资格、群记忆和群人格仍按群独立管理。引用、撤回、回复与提醒都留在原平台的原会话或话题内。

飞书会核对应用、组织和发送者身份。通过验证的同组织成员可直接私聊，初次接入只获得普通成员身份。系统保留封禁和解绑状态。需要共用 QQ 身份时仍要完成绑定。[桌面准入管理](PERMISSIONS.md#桌面准入管理)

## 启动与恢复

在 DeepSeek Harness 的「设置 → 肥鱼助手 → 运行总览」勾选 QQ 和飞书，点击「启动所选」。使用脚本时先[绑定实例](../Windows/README.md)，再双击 **Windows/Start-Fat-Fish-Assistant.cmd**。首次加载飞书组件可能较慢。等启动完成后分别私聊发送 `/help`。

只有一个平台无回复时，先检查 AstrBot 中该平台的连接。QQ 还要核对 SnowLuma 登录和反向连接，飞书要核对已发布的事件订阅。重启核心会同时中断两个平台。[故障排查](TROUBLESHOOTING.md)

## 提醒与主动投递

例如在 QQ 私聊发送 `/remind add-exact +30s once 喝水`，提醒仍发到该私聊。QQ 离线时提醒等待恢复，飞书可继续投递。QQ 需要同一机器人同时连接 OneBot 的 API 和事件通道，可使用 Universal 角色。

投递前会再次核对创建者和目标账号的权限。投递结果不明时，先用 `/remind show 编号` 核对原记录，避免重复创建。

## 人格与新实例

新实例通过安装向导初始化默认人格 `feiyu-v1`。只复制 `Persona_Master.md` 不会更新 AstrBot 的人格数据库。两边风格不一致时，分别用 `/persona list` 检查会话要求，再核对 Dashboard 的默认人格。

## 实现参考

[当前架构](developer/ARCHITECTURE.md) · [平台接口](developer/PROVIDER.md)
