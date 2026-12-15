# B 站阅读、推荐和公开互动

主人在已认证的私聊发 `/bili help` 看分类，`/help bili read` 和 `/bili read help` 都能查阅读用法。搜索、阅读和探索需开启[联网](CHAT.md)。发布、互动和私信还需机器人登录 B 站并开启对应能力。[绑定自己的 B 站账号](ACCOUNT.md) 后，主人可在 B 站私信聊天，通常约五分钟查收一次。其他账号请在 QQ 或飞书聊天。

| 操作 | 谁可以发起 | 还要检查什么 |
| --- | --- | --- |
| 搜索、阅读、推荐 | 主人私聊 | 开启联网，核对目标视频和作者 |
| 分析画面或音频 | 主人私聊 | `allow-upload` 会把指定样本交给外部模型 |
| 发布动态、修改公开内容 | 主人私聊 | 登录机器人账号，开启相应能力，按预览确认 |
| 自动互动和日总结 | 主人私聊授权 | 开启后可自动对外发布，先核对范围与期限 |
| 绑定自己的 B 站身份 | 已获准的账号在私聊操作 | 绑定不提升管理权限，详见[账号绑定](ACCOUNT.md) |

## 在私聊里直接提问

要核实肥鱼助手是否已登录 B 站，主人可以在私聊发送 `/bili login-status`，或问「帮我查一下现在 B 站的登录状态，不要更改设置」。这会向 B 站核对当前登录账号，仅返回核验结果，不显示账号编号或凭据。遇到限流、超时或账号不匹配时会单独说明。`/bili status` 用于查询探索或阅读任务进度。

搜索和阅读优先使用核验通过的 Bot 账号。只有未配置登录凭据或 B 站明确返回未登录时，才会匿名读取允许公开访问的内容。账号不匹配、核验超时或限流时，请先检查账号状态或稍后再试。解析短链接时不会携带登录凭据。收藏、通知、私信和发布等账号操作需要有效登录。

开启自然语言指令后，主人可以在已认证的私聊问「B 站每日推荐开了吗」「看看我设置的推荐兴趣」「上次探索进度如何」「B 站互动现在是哪种模式」。也可以查日总结、探索日程、作者公开活动、搜索候选或指定任务。查询具体目标时，请在本条消息中附上关键词、链接、UID 或任务号。搜索或阅读任务入队后仍需等待结果。

普通视频问答可以直接附链接。要从已读内容中推荐一条，请发 `/bili recommend`。启动探索、跨渠道推送、修改设置、上传样本和对外互动需走各自的显式授权流程。自然语言起草动态仍需核对预览和确认发布。

## 先找内容，再看细节

| 想做的事 | 用法 |
| --- | --- |
| 搜索 | `/bili search 海洋摄影`，等结果回到原私聊。`/bili results` 重看，`/bili results next` 翻页，`/bili results retry` 重试，`/bili results cancel` 停止 |
| 找相似视频或作者 | `/bili related 视频链接`、`/bili creator 42`。UID 也可换成作者主页、视频或动态链接。有下一页时用 `/bili creator next`，最多三批 |
| 阅读视频、动态或专栏 | `/bili read 链接`。`/bili status 任务号` 查进度，`/bili cancel 任务号` 取消。`/bili feedback 链接 喜欢这期的摄影技巧` 把评价提交到本人私聊记忆 |
| 查看动态评论 | 在同一条聊天消息中发送动态链接并问「评论里都说啥呢？」。肥鱼助手会读取首屏公开热评，回答范围仅限这次取得的样本 |
| 追问动态评论的回复 | 在同一 QQ 或飞书私聊收到评论答复后，两分钟内紧接着问「‘有意思’那条评论下边有人回复吗？」。请引用能唯一定位评论的原文片段。肥鱼助手会重新核对这条评论，只根据本次读到的公开回复回答 |
| 看评论和楼中楼 | `/bili comments 视频任务号 1 hot` 查第一页热评，`time` 按时间。`/bili thread 评论任务号 根评论编号 1` 查回复。可省略页码和排序 |
| 看字幕 | `/bili subtitles 视频任务号` 默认第一分 P。`/bili subtitles 视频任务号 2 list` 查第二分 P 的语言，`/bili subtitles 视频任务号 2 zh-CN 10 30` 读第 10 至 30 秒，语言请按列表填写 |

任务号来自上一步的回执。QQ 分享卡片含有效链接或可识别视频编号时，可直接引用它问「结尾讲了什么」或「第二 P 哪段弹幕最多」。字幕、评论、弹幕和封面受平台可见性限制。

### 看画面或听原声

对可公开播放的短单分 P 视频，`/bili frames 视频任务号` 在本机抽帧，`/bili media 视频任务号` 同时取开头音频。也可只说「听一下视频原声」。已配置本地采样时，主人可在 QQ 或飞书私聊附链接说「把第 8 秒附近的截图发给我」，指定截图限 90 秒内的单分 P 视频。

**以下命令直接授权本次向外部模型发送样本。** `/bili vision 视频任务号 allow-upload` 发送四张画面供分析，末尾可加 `subtitle-strip` 识别硬字幕或 `storyboard` 制作四格分镜。`/bili transcribe 视频任务号 allow-upload` 将开头最多 12 秒音频发给已配置的语音模型。结果只覆盖样本。

## 让肥鱼助手找视频

- `/bili interest mine` 看个人推荐兴趣，`/bili interest mine add 水下摄影` 增加主题，`/bili interest mine remove 水下摄影` 删除。追加 `on` 或 `off` 启停，例如 `/bili interest mine on`。把 `mine` 换成 `bot` 管理肥鱼助手自己的兴趣。请只填适合公开搜索的主题。
- `/bili explore` 按肥鱼助手的兴趣探索，`/bili explore push` 按你的兴趣找视频并尝试推送。前者可附公开视频或动态链接，后者可附视频链接。自动选片会跳过播放量不足 300 的视频，直接阅读可用 `/bili read 链接`。`/bili status` 查最近一次手动探索。
- `/bili recommend` 从已读内容中推荐一条。收到推荐的主人可在 30 分钟内用 `/bili share qq` 分享给自己，或用 `/bili share 推送编号 lark` 指定一条。QQ 和飞书需能确定唯一的目标私聊。B 站私信和公开 @ 需要绑定本人账号，公开 @ 还需开启互动。发送结果不明时用 `/bili share reconcile` 查私信或 `/bili share reconcile bili_mention` 查公开 @。

### 定期探索、推荐和发布

默认按本机时区执行，有效七天。末尾可加 `tz=Asia/Taipei`，以及 `until=7d`、`until=2030-12-31`（当天结束）或 `until=permanent`。全天可省略时段或填 `00:00 24:00`。错过的探索时段不补跑。手动探索不占定时次数。

| 目标 | 开启示例 | 查看与关闭 |
| --- | --- | --- |
| 按肥鱼助手兴趣探索 | `/bili schedule on` 默认全天每天一次，每轮最多三个视频。`/bili schedule on 09:00 21:00 2 3` 改为时段内两轮 | `/bili schedule`、`/bili schedule off` |
| 按我的兴趣找新视频并推荐 | `/bili daily-recommendation on 09:00 21:00 2 3 qq 1` 每天两轮，每轮最多三个，合适时立即尝试送达，每天最多一条。每轮至少留五分钟 | `/bili daily-recommendation`、`/bili daily-recommendation off`。`/bili schedule owner` 查看主人兴趣探索计划 |
| 定时推荐已读内容 | `/bili recommend at 20:00 bili_dm 1` 定点发送，或 `/bili recommend on 09:00 21:00 here 1` 在时段内发送 | `/bili recommend status`、`/bili recommend off` |
| 自动公开发布日总结 | `/bili policy at 21:00 highlight 1 7` 每七天最多一篇，周期可设 1 至 31 天。`/bili policy on summary 1 19:00 22:00` 允许每天在时段内发一篇 | `/bili policy`、`/bili policy off`。`/bili policy reconcile` 核对已提交结果 |

渠道可填 `here`（默认原私聊）、`qq`、`lark`、`bili_dm`（B 站私信）或 `bili_mention`（**视频评论区公开 @**）。推荐上限默认一条，也受连续 24 小时额度约束。没有合适的新内容或渠道不可用时可能收不到。

日总结默认关闭。启用后按授权自动发布，**无需逐篇确认**。`summary` 汇总阅读，`highlight` 重点写一篇，`both` 自动选择。缺少可用的公开阅读材料时跳过。跨日周期从授权当天起算，每个发布日最多一篇。

## 发动态和评论

下列草稿、回复和删除请求都会先发预览。核对最新版正文、图片顺序或删除目标，在原私聊 90 秒内发 `/confirm` 或 `/cancel`。收到处理回执后等平台结果，结果不明时先核对，避免重复提交。

| 操作 | 用法 |
| --- | --- |
| 起草动态 | `/bili publish draft 今天去看海了`。QQ 或飞书可随消息附 1 至 3 张图片，也可引用自己发过的原图请肥鱼助手起草。收到预览后可说「短一点」再确认新版 |
| 用 Word 改稿 | 预览期间发 `/bili publish word`。收到文件后 30 分钟内在同一私聊单独发回同名附件。改名后随文件附 `/bili publish import`。收到新预览再确认 |
| 核对发布或删除 | `/bili publish reconcile` 查最近提交。`/bili revise delete 动态链接` 预览删除自己的动态，`/bili revise reconcile` 核对删除结果 |
| 发公开评论 | `/bili comment draft 已读任务号 谢谢分享`，或 `/bili comment reply 评论任务号 评论编号 谢谢解答`。`/bili comment edit 谢谢补充` 改稿，`/bili comment reconcile` 核对结果 |

提交成功后，助手还会重新读取评论或动态。登录账号能看到自己发布的内容，仍需核实其他人也能看到。若平台没有明确返回公开状态，结果会标为未知。请先用表中的核对指令检查原提交，避免重复发送。

## 点赞、收藏和自动回复

先检查实例是否允许相应操作。点赞和收藏用 `add` 提交，结果未明时先查 `pending`，按回执核对。

| 内容 | 查询、提交与核对 |
| --- | --- |
| 视频 | `/bili like status 视频任务号`、`/bili like add 视频任务号`、`/bili like pending`、`/bili like reconcile` |
| 动态 | `/bili like-dynamic status 动态任务号`、`/bili like-dynamic add 动态任务号`、`/bili like-dynamic pending`、`/bili like-dynamic reconcile` |
| 机器人私有收藏夹 | `/bili favorite-status 视频任务号`、`/bili favorite add 视频任务号 方便复习`、`/bili favorite pending`、`/bili favorite reconcile` |

`/bili interact` 查模式。`/bili interact restricted` 限机器人和指定作者的公开视频、动态，`/bili interact full` 放开作者范围，`/bili interact off` 停止互动。开启后约每五分钟检查公开 @ 和评论，符合条件时可自动回复，无需逐条确认。关闭互动后仍可聊天、阅读和使用独立日程。

`/bili access 42` 查看 UID 的[互动身份](../PERMISSIONS.md#b-站账号与权限)，加 `refresh` 刷新。`/bili reply-policy` 看规则，`/bili reply-policy save 3 users=100 42` 将陌生用户和肥鱼助手用户每人连续七天的回复额度分别设为 3 和 100，并指定受限模式作者 UID 42。可列多个 UID。额度范围 0 至 100，填 0 停止该类自动回复。

[返回指令目录](../COMMAND_REFERENCE.md) · [B 站设置插件](../../examples/dsh/ffa-bilibili-settings/README.md)
