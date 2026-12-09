# 聊天指令

在当前会话发送 `/help` 查看可用操作。`/help 命令` 与 `/命令 help` 显示同一子菜单。每行给出一条指令、方括号内的参数和中文说明。

启用自然语言指令后，可以直接提出明确的管理请求，例如「从现在起先说结论」，或「半小时后提醒我喝水」。助手提交操作，由程序核对权限并发送系统回执。回执后的短人格回复按句号「。」、问号、感叹号和换行分成独立消息。本轮是否完成以系统回执为准。

### 创建提醒

- 严格参数模式用 `/remind add-exact 时间 循环 事项`，例如 `/remind add-exact +30s once 喝水`。时间可用台北时间 `YYYY-MM-DDTHH:MM[:SS]`，也可用 `+30s`、`+5m`、`+2h` 或 `+1d`。循环必须明确填写 `once`、`daily`、`weekly`、`monthly` 或 `every:30m` 等固定间隔。每周及每月以首次触发日为准，当月没有相应日期时跳过。
- 自然语言模式用 `/remind add 每天早上8点提醒我喝水`，也可在启用自然语言指令时直接说「提醒我……」。聊天模型依据完整请求将口语时间换算成明确时间并整理循环及事项，再由程序校验写入。关闭自然语言指令时，显式 `/remind add` 仍可解析其提醒参数。
- 获准的群管理者可以用 `/remind addto-exact 账号 时间 循环 事项` 或 `/remind addto 账号 自然语言描述` 给指定群成员创建提醒。

| 操作 | 用法 |
| --- | --- |
| 主人初始化 | 私聊 `/owner`，同一账号发送 `/owner 验证码` |
| 邀请绑定 | `/invite`，在另一个平台的机器人私聊发送 `/link 邀请码` |
| 绑定指定账号 | 在获准的私聊发送 `/invite bilibili <B站UID>`，在 5 分钟内用指定账号向提示的机器人发送 `/link 邀请码`。验证成功会回复到发送 `/link` 的 B 站私聊，回执仍受平台私信限制。可在发起处使用 `/invite bilibili <B站UID> status` 查询，或用 `/invite bilibili <B站UID> cancel` 取消。旧的 `/bili bind` 仍兼容。有聊天准入的已绑定账号默认可在 B 站私聊，回复仍受平台可达性限制。主人可用 `/bili access <B站UID> revoke-dm` 单独关闭。 |
| 解绑 | `/unlink 平台 实例 账号` |
| 角色 | `/role`，管理者可在私聊申请 `/role grant 平台 实例 账号 member` |
| 群准入 | 主人可在群内 @机器人并发送 `/whitelist add` 或 `/whitelist remove`。私聊也支持 `/whitelist list`、`/whitelist add 群号` 和 `/whitelist remove 群号`。 |
| 群参与 | `/groupmode`，有权管理时可选择 `mention` 或 `smart` |
| 确认 | 系统回执要求确认时，由同一账号在原会话发送 `/confirm` 或 `/cancel`。预览送达后 90 秒内有效，超时自动取消。新的预览替换此前的待确认操作，无需输入内部编号。在 B 站动态预览中，也可在原私聊直接说「可以发了」或「确定删除」，确认当前预览对应的操作。图文确认后会先收到处理回执。 |
| 查询与更正 | `/memory search 关键词`、`/memory update 编号 新内容` |
| 删除 | `/memory delete 编号`、`/memory reset`（范围重置需再次确认） |
| 开关 | `/memory status`、`/memory on`、`/memory off` |
| 人格 | `/persona help`，私聊回复长度使用 `/personal 简短`、`/personal 标准` 或 `/personal 详细` |

## B 站后台任务（N02 开发预览）

管理命令在主人已认证的私聊中使用。获准用户可管理自己的推荐兴趣和分享本人收到的推荐。使用推荐功能还需要主人授予推荐权限。读取、搜索和探索需要开启当前会话的联网权限。

| 操作 | 用法 |
| --- | --- |
| 提交和查看 | 主人可说「帮我在 B 站搜一下 DeepSeek」或使用 `/bili search <公开关键词>`。完成后自动在原会话回复。`/bili results` 可再查看最近结果，`/bili results next` 请求下一页并等待自动回复，`/bili results cancel` 取消当前搜索。阅读时另发链接并说明要读，或用 `/bili read <B 站链接>`。其他读取任务可用 `/bili status <任务 ID>` 和 `/bili cancel <任务 ID>`。用 `/bili related <B 站 BV 链接>` 查询平台返回的相关视频，完成后在原会话自动回复。用 `/bili creator <B 站链接>` 查看视频或动态作者的主页与公开活动，也可直接提供创作者主页或 UID，例如 `/bili creator 42`。列表来自公开空间动态，视频动态可附原视频链接。平台限制读取时会提示原因并保留主页。结果提示可继续时，在原私聊用 `/bili creator next` 查看最新创作者查询的下一批，最多三批。 |
| 按需阅读 | 在允许联网的私聊中发 B 站视频链接，并说明希望读字幕、弹幕、评论、楼中楼或封面。回复会区分原文、样本和不可访问的材料。 |
| 定时推荐 | 定点用 `/bili recommend at <时区> <HH:MM> <到期时间> [渠道] [每日上限]`，时段用 `/bili recommend on <时区> <开始> <结束> <到期时间> [渠道] [每日上限]`。渠道可填 `here`（原私聊）、`qq`、`lark`、`bilibili_dm`（B 站私信）或 `bilibili_mention`（视频评论区 @）。省略时默认在原私聊每天最多推荐 1 条，上限可设 1 至 10 条。仅发送给订阅接收者本人，B 站渠道需要绑定和相应授权。 |
| 定点日总结 | `/bili policy at <IANA 时区> <HH:MM> <带时区到期时间> <summary或highlight或both> [额度] [间隔天数]`。默认关闭，主人启用后默认每日最多一篇。定点设置可指定 1～31 天，间隔超过一天时每个发布日最多一篇。策略允许的发布无需逐条确认。 |
| Word 修改稿 | 暂存预览期间发 `/bili publish word`。在收到 Word 后 30 分钟内，将同名 Word 作为独立附件发回原私聊。改名时，在发送文件的同一条消息中附 `/bili publish import`。编辑稿确认后重新预览，再用 `/confirm`。 |
| 视频证据 | `/bili comments <视频任务 ID> <页码> [hot或time]`、`/bili thread <评论样本任务 ID> <根评论 ID> <页码>`、`/bili subtitles <视频任务 ID> <分 P 编号> <list或语言> [开始秒 结束秒]` |
| 兴趣和推荐 | `/bili interest mine` 管理自己的推荐兴趣，`/bili interest bot` 管理肥鱼助手的探索兴趣。`/bili recommend` 在当前私聊返回一项已读内容。在本人 QQ 或飞书私聊设置定时推荐，到期可填写带时区日期（最长 31 天）或 `permanent`。用 `/bili recommend status` 查询，`/bili recommend off` 停用。获准用户除了验证并绑定 B 站账号，还需主人用 `/bili access <UID> grant-recommend` 授予推荐能力。 |
| 接收者分享 | 当前接收者可在已认证私聊使用 `/bili share <qq\|lark\|bilibili_dm\|bilibili_mention>` 分享本人最新有效推荐。已有推送编号的旧命令仍可使用。只发给原推荐接收者本人。QQ 和飞书优先选择接收者当前已获准的私聊，否则要求该渠道只有一个已验证且获准的私聊。B 站私信和公开 @ 须验证接收者的 B 站账号。公开 @ 还需主人开启相应的互动权限。分享入口有效 30 分钟。结果待对账时，私信用 `/bili share reconcile`，公开 @ 用 `/bili share reconcile bilibili_mention`。 |
| 探索 | 配置隔离 DeepSeek Harness 后使用 `/bili explore`，也可提供一个已授权探索的公开视频或动态链接。 `/bili schedule on <IANA 时区> <开始 HH:MM> <结束 HH:MM> <带时区的到期时间>` 设置日内窗口，`/bili schedule off` 关闭。 |
| 自主日总结 | `/bili policy` 查看策略，`/bili policy reconcile` 核验待对账的日总结，`/bili policy off` 撤销。`/bili policy on <IANA 时区> <有时区的到期时间> <范围> [每日额度] [开始HH:MM 结束HH:MM]` 启用。summary 汇总阅读，highlight 重点写一篇，both 根据可用材料自动选择。默认每日一篇，默认时段为授权时区 21:00 至当天结束。每篇都从已完成的公开阅读谈感想，沿用当前会话设置的说话风格并附来源。缺少可用阅读概括时跳过。 |
| 纯文本或图文动态 | 主人可直接请肥鱼助手起草日常动态，也可要求依据指定 B 站内容写感想。已有正文可用 `/bili publish draft <正文>`，在 QQ 或飞书私聊可随文字附 1–3 张图。在 QQ 私聊也可说「用刚刚聊过的两张漫画发个 B 站动态」，引用主人在该会话近期发送的图。完整预览会保留顺序。图文发布优先使用平台提供的原图。符合上传限制且无需移除附加信息的 PNG 保留原字节，其他支持的图片转换为无损 PNG，超限时才缩小。草稿正文统一以纯文本展示，支持普通换行和编号。收到预览后，可在原私聊说「短一点，口语些」改稿，或发「取消」或 `/cancel` 撤销。每次收到新版后，都须在 90 秒内明确同意发布这一版，或发送 `/confirm`。结果未知时用 `/bili publish reconcile` 核对最近一次提交。 |
| 删除已发布动态 | 主人在认证私聊使用 `/bili revise delete <动态链接>`。删除预览送达后，在原私聊 90 秒内明确同意删除或发送 `/confirm`。也可直接说取消或发送 `/cancel`。B 站接受删除后会在原私聊回报。 |
| B 站公开视频音频转写 | 主人可使用 `/bili transcribe <已读短单分P视频任务ID> allow-upload`，同意将匿名可播放视频的开头最多 12 秒发送给已配置的 DeepSeek ASR。结果标为带明确覆盖范围的部分证据。 |
| B 站公开视频画面分析 | 主人可使用 `/bili vision <已读短单分P视频任务ID> allow-upload`，同意将匿名可播放视频的四张抽样图片发送给已配置的视觉模型。结果提供采样点和模型观察。 |
| B 站视频点赞 | 主人可使用 `/bili like status <已读视频任务ID>` 核验近期状态。实例配置并打开互动总闸后，可用 `/bili like add <已读视频任务ID>` 添加。通过 `/bili like pending` 或原操作的 `like reconcile` 命令处理待对账记录。 |
| B 站动态点赞 | 对已核验的公开动态使用 `/bili like-dynamic status <已读动态任务ID>`。开启点赞实例能力和互动总闸后，可使用 `/bili like-dynamic add <已读动态任务ID>`。通过同命令的 `pending` 和 `reconcile` 处理待核验操作。 |
| B 站收藏状态 | 主人可用 `/bili favorite-status <已读视频任务ID>` 检查已配置的 Bot 私有收藏夹是否包含指定视频。该指令只读取远端成员状态。主人开启实例收藏能力和互动总闸后，可用 `/bili favorite add <已读视频任务ID> <理由>` 添加。用 `/bili favorite pending` 找回待对账操作，并用同一操作的 `favorite reconcile` 参数核验。 |
| 评论区自动回复 | 在「Bilibili → 互动」设定作者范围和陌生用户七天额度。旧版 `reply-watch` 链接及时间设置已停用。 |

搜索仅返回候选。视频、图文动态及专栏可能只取得部分证据，具体范围以任务回执为准。动态发送和 B 站私信需要独立的 Bot 登录与相应能力配置。图文发布收到 B 站返回的链接后会告知你。图文发布和删除的公开结果会自动核验，核验成功后在原私聊报告。主人在认证私聊发送 `/bili policy`，可查看当前 Bot 的动态写入风控或限流告警。[Bilibili 接入与运行限制](developer/PROVIDER.md)

主人也可以在已绑定且开启联网的 B 站私聊发 `/bili read <B 站链接>`。私信空闲时，肥鱼助手的查收间隔最长三分钟。收到入队回执后，阅读结果会在私信发送间隔结束后回到原会话，默认间隔为一分钟。无法读取时会说明原因或提示暂未取得结果。等待自动回复时只需发送一次。

在 QQ 私聊引用一条原消息，可以用其中的图片或明确指向的文案起草动态。要求按图写感想时，肥鱼助手会优先看本次选中的图。识别不了会请你补充画面描述。说「发个可爱的吐槽动态」时，会结合这段对话确认发布平台；没有足够上下文时会问你是否要发到 B 站。

## 会话与权限设置

在 QQ 群或飞书群中操作时，先使用平台自带的 @ 功能点名机器人。私聊无需 @。没有准入的群先由主人开通，并在原群完成确认。

| 操作 | 用法 |
| --- | --- |
| 人格条目 | `/persona list`、`/persona add 内容`。全局设置见 `/globalpersona help`。 |
| 新建对话 | 私聊 `/new` |
| 联网与自然语言操作 | 主人或全局管理员用 `/websearch global on\|off` 和 `/naturalcommand global on\|off` 管理全局开关，省略 `on` 或 `off` 查看状态。全局默认关闭。全局开启后，普通成员可在本人私聊、群管理员可在获准群内用对应的 `/websearch on\|off` 或 `/naturalcommand on\|off` 管理当前会话。 |
| 网页来源显示 | `/websearch sources` 查看，`/websearch sources on\|off` 切换当前会话的搜索及网页阅读来源显示，默认开启。普通成员可设置本人私聊，群管理员可设置本群。 |
| 群参与冷却 | 群管理员可用 `/groupsettings cooldown 秒数` |
| 群限制 | `/blacklist list`、`/blacklist add 账号`、`/blacklist remove 账号`。可用一条原生 @ 选取目标成员。 |
| 提醒与回执 | `/remind help`、`/history`、`/undo` |

联网搜索和链接阅读使用 DeepSeek ChatBot 原生工具，并优先复用当前会话的官方 DeepSeek 聊天凭据。联网与自然语言管理的开关独立设置。[DeepSeek Web Tools](https://api-docs.deepseek.com/guides/web_tools/)

- 互动模式可在「Bilibili → 互动」设置，也可用 `/bili interact full|restricted|off`。完全模式处理全天的公开互动，无需填写内容链接。受限模式覆盖 Bot 与指定作者的公开视频和动态。陌生用户默认滚动七天最多回复两条，Bot 已关注的账号不受此额度限制。禁用模式只显示模式选择。聊天、读取和独立日程仍可用。
- 已形成有效内容卡的公开阅读才可触发自动评论。评论按账号与内容去重，受平台限流、账本未决状态及滚动额度限制。回复以核验过的公开通知与评论父链为依据，陌生人的 @ 仅能触发同一公开线程内的回应。
- 日总结的定点周期可选每天、每两天或每周等。命令为 `/bili policy at <时区> <HH:MM> <带时区到期时间> <范围> [当日额度] [周期天数]`。跨日周期以授权当天为起点，每个周期最多一篇。首次配置默认使用本机时区。
- 深读按问题启用所需证据。例如「看一下第二 P 的弹幕热区」会读取该分 P 的弹幕快照。硬字幕采样由 `/bili vision <已读视频任务 ID> allow-upload subtitle-strip` 单独触发。用 `storyboard` 可改为四格分镜。
- 「聊天」集中设置全局联网、自然语言指令、聊天偏好与肥鱼助手自主兴趣。可开启自主学习。它从多篇已读公开内容中学习共同主题，不改变个人推荐兴趣。

安装本机 DeepSeek Harness 设置插件后，可在「设置 → Bilibili」管理同一套策略。插件的部署方法见 [Bilibili 设置插件](../examples/dsh/ffa-bilibili-settings/README.md)。

### 持续授权

探索、推荐和周期总结的到期参数接受 `permanent` 或「永久有效」。到期字段也可继续使用带时区的 ISO 日期。使用对应命令的 `off` 可随时停止；身份撤权、能力停用、频率限制和执行窗口仍然有效。待确认操作继续在 90 秒后过期。


### B 站全天日程及 QQ 分享卡片

定时探索可选择全天或指定时段，并设定每天最多探索 1 至 12 条。先在「设置 → 聊天」启用肥鱼助手的自主兴趣并添加至少一个主题。在允许时段内分散安排，每次最多读取一条，不补跑错过的时段。命令为 `/bili schedule on <时区> <开始HH:MM> <结束HH:MM或24:00> <到期时间或permanent> [每日条数]`。全天填写 `00:00 24:00`。

每日推荐可选每日定点或指定时段。全天填写 `00:00 24:00`。每日上限高于 1 条时，合格推荐会分散送达。定点从指定时间起开放五分钟。错过的推荐机会不补发，实际数量取决于合格内容和渠道是否可用。每日上限也适用于连续 24 小时。

用 `/bili reply-policy` 查看回复规则，或用 `/bili reply-policy save <陌生用户七天额度> [作者UID…]` 保存。以 `0` 禁止对陌生用户自动回复。旧的定时链接监听已停用。

从 Bilibili 手机客户端转发到 QQ 的卡片，若含有效公开链接或可识别的视频编号，会按普通 B 站链接处理。要获取完整摘要或指定弹幕、封面等证据，可继续用文字说明。
