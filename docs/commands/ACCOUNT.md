# 绑定账号和管理群聊

发送 `/role` 查看自己的角色。下文「全局管理员」的操作主人也能做。除特别说明外，收到确认提示后，请用同一账号在原会话 90 秒内发 `/confirm` 或 `/cancel`。

## 第一次使用或换平台

| 场景 | 在机器人私聊中操作 |
| --- | --- |
| 新实例尚无主人 | 发 `/owner`，五分钟内用同一账号在原私聊发 `/owner 验证码`。第一个验证成功的账号成为主人 |
| 登录[管理面板](../PANEL_ACCESS.md) | 用已获准私聊的账号发 `/panel`。请把第一条消息中的一次性口令填入面板，时限见第二条说明。非主人也可登录自己的页面，具体权限由管理员设置 |
| 访客或更高角色绑定另一平台 | 在要保留身份的账号上发 `/invite`，五分钟内用另一平台账号私聊发 `/link 邀请码`。请先阅读[身份替换的影响](../PERMISSIONS.md#首次设置) |
| 绑定自己的 B 站账号 | 确认后会替换该 UID 原有的独立普通身份。请在要保留的账号私聊发 `/invite bili 123456`，三分钟内用该 UID 向指定的 B 站机器人私信 `/link 邀请码`。验证期间每 15 秒查收一次。原私聊用 `/invite bili 123456 status` 查进度，`/invite bili 123456 cancel` 停止 |
| 解除自己的绑定 | 发 `/unlink qq`、`/unlink lark` 或 `/unlink bili`，核对账号再确认。每个平台只能绑一个账号，主人须保留至少一个绑定 |

## 让机器人进群说话

1. 全局管理员在同平台私聊发 `/whitelist list` 查看授权群，`/whitelist add 群号` 直接开通，`/whitelist remove 群号` 直接停用。主人也可以在目标群直接 @机器人发 `/whitelist add` 或 `/whitelist remove`。不要引用消息或带附件。
2. 本群管理员用 `/groupmode` 查模式，`/groupmode mention` 设为只在被 @ 时回复，`/groupmode smart` 允许主动插话，切换立即生效，也可用 @、@触发、智能、智能插话。`/groupsettings` 查冷却时间，`/groupsettings cooldown 120` 让两次插话至少间隔两分钟，可填 30 至 1800 秒。
3. 如果希望全群都能调整模式、冷却、群人格和会话开关，主人可在已授权的 QQ 群发 `/whitelist trust add` 并在群内确认。仅 @ 模式下两条都要 @机器人。**电脑功能启用时，成员也能将共享截图发到群里、在电脑主屏播放彩蛋。** 请先检查[电脑共享范围](WORK.md)。
4. 主人可在本群发送 `/whitelist trust remove`，取消群信任并保留白名单。可在命令末尾加本群群号。仅 @ 模式下需 @机器人。撤销后普通成员不能再调整群模式，已设置的模式保持不变。`/whitelist remove` 会撤销整个群的准入。
5. 主人也可用 QQ 私聊 `/whitelist trust add 群号` 并确认。`/whitelist trust list` 查可信群，`/whitelist trust remove 群号` 直接撤销信任，保留普通群准入。

## 管理成员

| 操作人和会话 | 指令与效果 |
| --- | --- |
| 全局管理员私聊 | `/role grant lark main 账号 member` 授予成员资格，替换示例实例名 `main` 和账号。平台可填 `qq`、`lark`、`bili`。`blocked` 封禁，`admin` 授予全局管理权。授予全局管理权需主人确认，撤销限主人 |
| 全局管理员私聊查看，主人私聊任免 | `/globaladmin list` 查看当前平台名单。`/globaladmin add 账号` 或 `/globaladmin remove 账号` 分别用于确认后任命或直接降为成员。也可写 `/role global list`、`/role global add 账号`、`/role global remove 账号` |
| 本群管理员在群内 | `/role list` 查本群管理资格。QQ 随群主、群管理员及全局管理身份变化 |
| 全局管理员在飞书群 | `/role moderator-add 账号` 或 `/role moderator-remove 账号`，可用原生 @ 选一个人，任命需确认，撤销立即生效 |
| 全局管理员在飞书私聊 | `/role list 群号` 查看，`/role add 账号 群号`、`/role remove 账号 群号` 任免。也可用 `/role set 账号 admin 群号` 或把 `admin` 换成 `friend`，按提示确认。**`/role remove 账号 all` 直接撤销该账号在当前机器人各群的管理权** |
| 原操作人在原会话 | `/role undo` 尝试撤销最近一次可撤销的管理员变更，记录保留 15 分钟 |
| 本群管理员在群内，或全局管理员私聊 | `/blacklist list` 查名单，`/blacklist add 账号` 限制使用，`/blacklist remove 账号` 解除。群内仅作用于本群，可 @ 一名成员。私聊操作会变更全局角色，解除封禁时原普通成员恢复成员资格，其他角色按访客处理 |

在原会话使用 `/undo whitelist`、`/undo groupmode`、`/undo blacklist` 可在 30 分钟内撤销最近一次变更。`/undo role` 和 `/undo globaladmin` 保留 15 分钟。期间有其他身份或授权变更时，撤销会被拒绝。停用后重新开通只按默认模式授权，不恢复旧群权限。停用后如需恢复原配置，主人可在原群 @机器人发送 `/undo whitelist`。

有多项待确认时，按提示发送 `/confirm 编号` 或 `/cancel 编号`。

[返回指令目录](../COMMAND_REFERENCE.md)
