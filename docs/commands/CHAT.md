# 调整对话、记忆和提醒

## 让回答更合适

| 会话与权限 | 用法 |
| --- | --- |
| 本人私聊 | `/new` 开始新对话。`/personal` 查看回复长度，可用 `/personal 简短`、`/personal 标准` 或 `/personal 详细` 调整 |
| 本人私聊、本群管理员或可信 QQ 群成员在群内 | `/persona` 调整当前会话。私聊也可写 `/privatepersona`，群内可写 `/grouppersona` |
| 主人或全局管理员私聊 | `/globalpersona` 调整全局表达要求 |

先发 `/persona list` 查编号。`/persona add 先说结论` 追加要求，`/persona edit 2 少用表情` 修改编号 2 的条目，`/persona remove 2` 删掉该条。`/persona set 用中文回答` 会替换整个列表，`/persona reset` 清空自定义要求，`/persona undo` 撤销最近一次变更。其他范围可替换开头的命令，例如 `/globalpersona list`。

面板和聊天指令共用同一份列表。人格要求不设业务字数上限，超过 300 字时面板会提示额外的 token 消耗。单次提交仍受所在聊天平台的消息大小和面板传输容量限制。多条要求按顺序分行注入，每条都有独立的项目符号。切换全局或群聊设置时，请先用对应的 `list` 查询编号。

## 联网和自然语言指令

日常模式下，自然语言指令在私聊和群聊中始终开启。开发者模式下，主人或全局管理员可用 `/naturalcommand global` 查看全局状态，追加 `on` 或 `off` 切换，默认关闭。联网搜索独立控制，两种模式下均默认关闭，可用 `/websearch global` 查看，追加 `on` 或 `off` 切换。

全局开启后，成员可设置本人私聊，本群管理员和可信 QQ 群成员可设置本群。`/websearch` 查看联网状态，`/websearch on` 开启，`/websearch off` 关闭。`/websearch sources` 查看是否显示网页来源，默认显示，追加 `on` 或 `off` 调整。开发者模式下，`/naturalcommand` 用同样的开关，例如 `/naturalcommand on` 后可以说「以后回答先说结论」。关闭后仍能用斜杠命令。

## 查找和更正记忆

在私聊管理自己的记忆，在群里操作会涉及本群内容。请勿把私密资料发到群里。详见[长期记忆](../MEMORY.md)。

- 私聊用 `/memory remember 我喜欢无糖咖啡` 记录自己的事实。群管理员可用 `/groupmemory remember 内容` 写入群记忆。
- `/memory search 咖啡` 查询，再用 `/memory update 编号 喜欢无糖咖啡` 更正本人记录。`/memory status` 查看状态。
- 本人私聊或本群管理员可用 `/memory on`、`/memory off` 启用或暂停，`/memory delete 编号` 申请永久删除一条，`/memory reset` 申请清空当前范围，两者均需确认。
- 白名单群默认开启群长期记忆。管理员明确关闭后保持关闭，移出白名单则暂停使用。本群管理员可用 `/groupmemory status`、`/groupmemory on`、`/groupmemory off` 查看或切换本群记忆，用 `/groupmemory search 例会` 查找，再用 `/groupmemory update 记忆键 周四开例会` 或 `/groupmemory delete 记忆键` 修改或删除。`/groupmemory reset` 清空本群共享记忆，需确认。仅加入可信群不会获得群记忆管理权。帮助中列出的 `/groupmemory remember` 目前无法直接写入新记录。

## 安排文字提醒

- 严格参数模式用 `/remind add-exact 时间 循环 事项`，例如 `/remind add-exact +30s once 喝水`。时间可用台北时间 `YYYY-MM-DDTHH:MM[:SS]`，也可用 `+30s`、`+5m`、`+2h` 或 `+1d`。循环必须明确填写 `once`、`daily`、`weekly`、`monthly` 或 `every:30m` 等固定间隔。每周及每月以首次触发日为准，当月没有相应日期时跳过。
- 自然语言模式用 `/remind add 每天早上8点提醒我喝水`，也可在启用自然语言指令时直接说「提醒我……」。聊天模型依据完整请求将口语时间换算成明确时间并整理循环及事项，再由程序校验写入。关闭自然语言指令时，显式 `/remind add` 仍可解析其提醒参数。
- 获准的群管理者可以用 `/remind addto-exact 账号 时间 循环 事项` 或 `/remind addto 账号 自然语言描述` 给指定群成员创建提醒。

例如在群里给自己发 `/remind add-exact +5m once 看烤箱`，管理员代设可用 `/remind addto 账号 明早八点交表`。提醒服务需已启用，发送时会重新检查权限。

| 操作 | 在创建提醒的会话里发送 |
| --- | --- |
| 查看本人提醒，管理员查看本群提醒 | `/remind list` 查编号，`/remind show 编号` 查详情和投递记录 |
| 改时间或事项 | `/remind time 编号 +2h`、`/remind text 编号 带上钥匙` |
| 暂停、恢复循环或删除 | `/remind pause 编号`、`/remind resume 编号`、`/remind delete 编号` |
| 按时间选本人提醒 | `/remind select 每周一 +2h` 将唯一匹配项改到两小时后。**`/remind select 明天` 省略新时间会直接删除唯一匹配项**。想查看请用 `list` |
| 查看语音支持 | `/remind audio` 提示当前只支持文字 |

`/reminder` 和 `/remind` 通用。刚刚误操作时可用 `/undo remind` 尝试撤销。

## 使用模式

主人在私聊发送 `/mode` 查看当前模式，用 `/mode daily` 或 `/mode developer` 切换整个实例。也可以在 DeepSeek Harness 的「设置 → 肥鱼助手 → 聊天与指令」中切换「开发者模式」开关，关闭即为日常模式。未设置时沿用开发者模式。切换模式不会改变角色或群授权。

| 功能 | 日常模式 | 开发者模式 |
| --- | --- | --- |
| 帮助 | `/help` 只列常用指令，`/help all` 查看完整清单。未列出的指令仍可按原权限执行 | `/help` 查看完整帮助 |
| 自然语言指令 | 始终开启，无法单独关闭 | 恢复原有设置，全局和当前会话都开启时可用 |
| 自然语言操作回执 | 通常只收到人格回复 | 可以同时收到【系统】执行结果和人格回复 |
| 耗时任务的等待提示 | 只发人格提示 | 同时发送【系统】进度和人格提示 |

两种模式都保留斜杠指令的【系统】回执。即使使用自然语言发起任务，电脑任务的提问、审批和 Agent 原文等需要准确转达的消息也会保留【系统】标记。指令已返回结果但人格回复生成失败时，肥鱼助手会尝试发送原始系统回执。若平台送达状态不明，请先查询任务状态，避免重复执行。

[返回指令目录](../COMMAND_REFERENCE.md)
