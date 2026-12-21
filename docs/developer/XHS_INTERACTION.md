# 小红书互动与赛博外包

## 管理端与 DSH

主人的管理接口和 DSH 设置邮箱使用 [动作表](../../panel/actions.json) 中的 `xhs` 分组。必须能定位已认证的主人私聊。普通成员入口拒绝这一分组。以下为后端接口，前端控件需单独验收。

| action | values | 对应指令 |
|---|---|---|
| status、enable、disable | 空列表 | `/xhs status`、`/xhs enable`、`/xhs disable` |
| interaction | off、restricted 或 full 其中一个 | `/xhs interact <模式>` |
| quota | 两个十进制非负整数字符串 | `/xhs interact quota <陌生人> <已核实用户>` |
| auto | reply 和 on 或 off | `/xhs interact auto reply on` 或 `off` |
| confirm、cancel | 10 位小写十六进制预览号 | 仅 `/xhs interact confirm` 或 `cancel`，不能审批发布和评论 |
| explore、schedule、budget | 分别为开关、小时、额度 | `/xhs explore on` 或 `off`、`schedule 12`、`budget 3` |

通过原管理接口提交 `{"section":"xhs","action":"quota","values":["3","100"]}` 时，`review` 表示已生成预览，尚未应用。仅可在原作用域确认一次。配置应用后读取 `settings.xhs` 的 `revision` 和 `explore_revision`。该快照不含会话凭据、兴趣词、用户标识和草稿。登录、外发、上传及执行任意命令均不在管理动作中。

## 运行边界

当前实现默认关闭。仅主人在已认证私聊中配置互动。操作需平台已启用、核实当前小红书账号和公开笔记。接口返回不全时可能无法执行。没有 IM、没有浏览器也可以使用内容模块。

- `/xhs interact status` 查看范围、额度和自动操作。用 `restricted` 限本人及指定作者，`authors <作者ID…>` 覆盖名单，`authors self` 清空，`full` 扩展至全部公开作者，`off` 立即停用。
- `/xhs interact quota 3 100` 设置每位陌生人及已核验用户滚动七天回复上限。未绑定的小红书账号一律按陌生人处理。用 `/xhs block add <用户ID>` 阻止对应笔记作者或评论者，另有 `list`、`remove`。
- `/xhs interact auto reply on` 开启可信回复，`off` 关闭。点赞、收藏、主动短评的授权项为 `like`、`favorite`、`comment`，不会随回复一起开启。授权不代表有可用的自动调度。
- `/xhs comment candidates` 拉取待核实通知。首轮只记边界。手动使用 `/xhs comment draft <笔记ID> <正文>` 或 `/xhs comment reply <笔记ID> <父评ID> <正文>`。用 `/xhs comment edit <预览号> <新正文>` 重新生成预览。
- `/xhs like status <笔记ID>` 查看点赞，`add` 添加。收藏用 `/xhs favorite`。仅支持添加，状态不明或已经添加时不切换。
- 按预览显示的同组 `confirm <预览号>` 或 `cancel <预览号>` 操作，90 秒内有效。仅同一主体、会话、账号和策略版本可确认。手动操作结果未知时查看该组 `pending`，用 `reconcile <任务号>` 只读核验。不要另起重复任务。本人可读的评论不代表他人可见。
- `/xhs outsource status` 显示赛博外包配置。可用 `off`、`manual`、`auto`、`scope self`、`scope <作者ID…>` 和 `quota 0…3`。当前适配器不支持结构化提及官方点点，`ask <任务>` 不会公开发问。仅有离线任务验证，不能据此宣称能收到真实答复。

## 开发与复验

`external_platform/xhs_interaction_evidence.py` 复用单篇笔记作者和父链校验。只有直接回复 Bot、原生提及 Bot 或 Bot 自有笔记顶层评论可自动回复。通知、昵称和普通文本不能授权。当前适配器只接受包含原生笔记与评论 ID 的通知，仅核实已加载评论页，缺失的父链和状态不补猜。自动回复经共享公开文案生成器，输入限公开标题、原评和获准的相关公开阅读。提交前重新核对公开性、父链、原评与权限。

`xhs-interaction.sqlite3` 按实例和账号隔离游标、待核实事件、预览、设置及操作。写前事务认领，未知结果保留预算和幂等键。账本只保存正文摘要，预览临时包含待发送文案。外包只接受固定公开问题类别。原生目标、手动或自动授权、同任务唯一、单笔记 24 小时冷却与账号评论额度均通过后才可认领。15 分钟等待与答复领取逻辑需在支持结构化提及的适配器完成实机验证后接入。

仓库根目录设置 `PYTHONPATH=src`，运行 `python -B -m unittest discover -s tests -p "test_xhs*.py"`。脱敏夹具仅证明程序决策，不验证真实接口。
