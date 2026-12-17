"""Public help for explicit Bilibili commands."""

_OWNER_HELP = {
    "explore": ("探索与即刻推荐", (
        ("explore [链接]", "按肥鱼助手的兴趣探索，也可以指定公开视频或动态。"),
        ("explore push [视频链接]", "按你的兴趣找视频，并按已启用的渠道尝试推荐。"),
        ("status", "查看本私聊最近一次探索进度。探索会跳过已读或播放量不足 300 的视频。"),
    )),
    "search": ("搜索与发现", (
        ("search <关键词>", "搜索公开视频，候选自动回到原私聊。"),
        ("results [next|retry|cancel]", "查看候选、翻页、重试或取消。"),
        ("related <视频链接>", "查找相关视频。"),
        ("creator <UID 或链接|next>", "查看作者及其公开活动，支持时用 next 继续。"),
    )),
    "read": ("阅读与查询", (
        ("read <链接>", "读取视频、动态或专栏。也可以说想看字幕、评论、弹幕或封面。"),
        ("status [任务编号]", "查看进度。"),
        ("cancel <任务编号>", "停止本私聊的读取任务。"),
        ("feedback <链接> <评价>", "把对此内容的评价提交到你的私聊记忆。"),
        ("comments <视频任务编号> [页码] [hot|time]", "默认读取第一屏热评。"),
        ("thread <评论任务编号> <评论编号> [页码]", "默认读取楼中楼第一页。"),
        ("subtitles <视频任务编号> [分P] [语言|list]", "默认第一分 P，自动选字幕语言。完整指令可以在末尾加起止秒数。"),
        ("frames <视频任务编号>", "仅在本机采样画面。media 可同时采样音频。"),
        ("vision <视频任务编号> allow-upload [subtitle-strip|storyboard]", "明确允许本次发送公开画面样本用于分析。"),
        ("transcribe <视频任务编号> allow-upload", "明确允许本次发送公开音频样本用于转写。"),
    )),
    "recommend": ("推荐与送达", (
        ("recommend", "从已读内容中推荐一条。用 recommend status 或 recommend off 查看或关闭定时推荐。"),
        ("recommend at 20:00 [bili_dm|bili_mention|here|qq|lark] [每日上限]", "每天定点推荐。"),
        ("recommend on [09:00 21:00] [渠道] [每日上限]", "在指定时段推荐，省略时全天。"),
        ("daily-recommendation on [09:00 21:00] [次数] [每次数量] [渠道] [每日上限]", "按你的兴趣探索并在完成后推荐。用 daily-recommendation 查看，用 daily-recommendation off 关闭。"),
        ("interest <mine|bot> [on|off|add <主题>|remove <主题>]", "管理你自己的推荐兴趣或肥鱼助手的探索兴趣。"),
    )),
    "schedule": ("探索日程", (
        ("schedule on [09:00 21:00] [每天次数] [每次数量]", "开启肥鱼助手的探索。省略时段时全天，每天一次，每次最多三条。"),
        ("schedule [off]", "查看或关闭自主探索。schedule owner 可查看或管理主人兴趣探索计划。"),
    )),
    "policy": ("自主日总结", (
        ("policy", "查看当前计划。"),
        ("policy at [21:00] [summary|highlight|both] [每日额度] [周期天数]", "设置定点发布。默认 21:00、汇总阅读、每个发布日最多一篇。"),
        ("policy on [summary|highlight|both] [每日额度] [开始时间 结束时间]", "允许在窗口内发布。默认汇总阅读，从 21:00 到当天结束。"),
        ("policy off", "关闭日总结。"),
        ("policy reconcile", "只读核对已提交的日总结。"),
    )),
    "publish": ("动态发布", (
        ("publish draft <正文>", "创建动态预览。QQ 或飞书可随消息附图，也可以用自然语言起草。"),
        ("publish word", "下载待发布稿的 Word 版。改名的稿件可随附件附 publish import。"),
        ("publish reconcile", "只读核对最近一次已提交的动态。"),
        ("revise delete <动态链接>", "预览删除自己的动态。用 revise reconcile 核对提交结果。"),
    )),
    "interact": ("评论与互动", (
        ("login-status", "只读核实肥鱼助手的 B 站登录状态和账号是否匹配。"),
        ("interact [full|restricted|off]", "查看或设置完全、受限或禁用模式。"),
        ("access <UID> [refresh]", "查看账号当前互动身份。"),
        ("comment draft <已读任务编号> <正文>", "创建公开评论预览。"),
        ("comment reply <评论任务编号> <评论编号> <正文>", "创建指定评论的回复预览。"),
        ("comment edit <新正文>", "修改待确认评论。comment reconcile 只读核对最近提交。"),
        ("like <status|add|pending|reconcile> [任务编号]", "查看或添加视频点赞。like-dynamic 用于动态。"),
        ("favorite add <视频任务编号> <理由>", "添加到已配置的私有收藏夹。favorite pending 查看待核对记录。"),
        ("favorite reconcile", "核对最近一次收藏。like reconcile 和 like-dynamic reconcile 核对最近一次对应点赞。"),
        ("favorite-status <视频任务编号>", "只读查看收藏状态。"),
    )),
}
_SHARE_HELP = ("绑定和分享", (
    ("share <qq|lark|bili_dm|bili_mention>", "通过所选渠道分享原私聊的最近一条有效推荐。bili_dm 为 B 站私信，bili_mention 为评论区 @。"),
    ("share reconcile [bili_dm|bili_mention]", "只读核对分享，默认 B 站私信。"),
))
_ALIASES = {
    "results": "search", "related": "search", "creator": "search",
    "status": "read", "cancel": "read", "feedback": "read", "comments": "read", "thread": "read",
    "subtitles": "read", "frames": "read", "media": "read", "vision": "read", "transcribe": "read",
    "daily-recommendation": "recommend", "interest": "recommend", "revise": "publish",
    "comment": "interact", "like": "interact", "like-dynamic": "interact", "favorite": "interact",
    "favorite-status": "interact", "reply-policy": "interact", "access": "interact", "login-status": "interact",
}


def bili_help(private, owner, topic=None):
    if not private:
        return "请在已认证的私聊查看 B 站指令帮助。"
    catalog = {**(_OWNER_HELP if owner else {}), "share": _SHARE_HELP}
    if topic is None:
        return "\n".join(["B 站指令帮助。用 /help bili <类别> 或 /bili <类别> help 查看用法。",
                          *(f"/bili {name} help — {title}" for name, (title, _) in catalog.items())])
    selected = catalog.get(_ALIASES.get(topic, topic))
    if selected is None:
        return "当前会话没有此 B 站指令帮助。用 /bili help 查看可用类别。"
    title, examples = selected
    lines = [title, *(f"/bili {syntax} — {description}" for syntax, description in examples)]
    if topic == "share":
        lines.insert(1, "/invite bili <B站UID> — 绑定 B 站账号。追加 status 或 cancel 可查询或取消。")
    if topic in {"schedule", "policy", "recommend", "daily-recommendation"}:
        lines.append("省略时区和期限时使用本机时区、7 天。可加 tz=时区、until=日期、until=7d 或 until=permanent。")
    if topic in {"publish", "revise", "comment", "interact"}:
        lines.append("需要预览确认的操作，在原私聊 90 秒内用 /confirm 确认或 /cancel 取消。")
    return "\n".join(lines)
