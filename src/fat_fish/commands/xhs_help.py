"""Public multi-level help for explicit Xiaohongshu commands."""

_OWNER_HELP = {
    "read": ("阅读与深读", (
        ("read <链接>", "读取笔记正文、作者与基础信息。"),
        ("deep <链接>", "综合正文与图片生成公开内容概括。"),
        ("image <链接> <图号>", "查看指定图片的文字或画面细节。"),
        ("comments <链接> [页数]", "读取已加载评论，可指定展开页数（1–5）。"),
    )),
    "search": ("搜索与发现", (
        ("search <关键词>", "搜索公开笔记，每页显示 8 条候选。"),
        ("feed", "浏览首页推荐，每页显示 8 条候选。"),
        ("author <用户ID>", "查看指定作者的公开笔记列表。"),
        ("next", "查看上一份搜索、首页或作者列表的下一页。"),
    )),
    "explore": ("探索与推荐", (
        ("explore [status|run|on|off]", "查看、运行或启停自主探索。"),
        ("explore schedule <小时>", "设置每日自主探索时间（北京时间）。"),
        ("explore budget <数量>", "设置 24 小时探索篇数上限。"),
        ("interest <mine|bot> [on|off|add <主题>|remove <主题>]", "管理你的推荐兴趣或肥鱼助手的探索兴趣。"),
        ("recommend", "从已读公开笔记中推荐一条。"),
        ("share <here|qq|lark|xhs_dm> [推荐号]", "通过指定渠道分享推荐。"),
        ("daily-recommendation [on <渠道> <小时>|off]", "管理定时推荐。"),
        ("policy [schedule|on|off|reconcile]", "管理阅读总结计划（当前仅本地预览）。"),
    )),
    "interact": ("评论与互动", (
        ("interact [status|off|restricted|full]", "查看或设置互动模式。"),
        ("interact authors <ID|self>", "设置允许互动的作者范围。"),
        ("interact auto <reply|comment|like|favorite> <on|off>", "独立开关自动互动动作。"),
        ("comment draft <笔记链接或ID> <正文>", "创建公开评论预览。"),
        ("comment reply <笔记链接或ID> <评论ID> <正文>", "创建指定评论的回复预览。"),
        ("comment candidates <笔记链接或ID>", "查看可核实的互动候选。"),
        ("like <status|add> <笔记链接或ID>", "查看或点赞笔记（已点赞不会取消）。"),
        ("favorite <status|add> <笔记链接或ID>", "查看或收藏笔记（已收藏不会取消）。"),
        ("block <list|add|remove> [用户ID]", "管理小红书互动黑名单。"),
        ("outsource [status|off|manual|auto]", "查看或设置「赛博外包」（当前仅在支持结构化提及时可用）。"),
    )),
    "publish": ("图文发布", (
        ("publish draft <标题> 换行写正文并附图", "创建图文草稿预览。"),
        ("publish edit|images|preview|word|import", "改稿、换图、查看预览或导入 Word 稿件。"),
        ("publish status|reconcile", "查看发布状态或只读核对作品。"),
        ("confirm", "在 90 秒内确认当前待发布预览。"),
        ("cancel", "取消当前待发布预览。"),
    )),
    "chat": ("私信与群聊", (
        ("chat [status|on|off]", "查看或开关小红书私信收发与群聊同步。"),
        ("chat mode <auto|poll>", "设置聊天同步方式。"),
        ("chat sync", "立即同步一次私信与群聊会话。"),
        ("chat send <账号> <正文>", "向指定小红书账号发送私信。"),
        ("chat access <账号> [allow|deny|default]", "查看或设置私聊准入。"),
        ("bind invite <目标ID>", "发起小红书账号绑定挑战。"),
        ("bind link <一次性码>", "完成绑定核验。"),
        ("bind [status|cancel|unlink]", "查看、取消或解除绑定。"),
        ("group list", "查看群聊白名单。"),
        ("group <allow|deny> <群ID>", "加入或移出群聊白名单。"),
        ("group mode <群ID> <readonly|mention>", "设置群聊模式。"),
        ("group <memory|summary> <群ID> <on|off>", "开关群记忆或总结。"),
    )),
    "account": ("账号与状态", (
        ("status", "查看小红书当前运行状态。"),
        ("capabilities", "查看当前可用的功能范围。"),
        ("account [status|login|verify|logout]", "查看、扫码登录、核验或退出小红书账号。"),
        ("enable", "启用小红书功能。"),
        ("disable", "停用小红书功能。"),
        ("task [list|show|reconcile|cancel]", "查询或对账互动任务。"),
    )),
}

_ALIASES = {
    "deep": "read", "image": "read", "comments": "read", "shared": "read",
    "feed": "search", "author": "search", "next": "search",
    "interest": "explore", "recommend": "explore", "share": "explore",
    "daily-recommendation": "explore", "policy": "explore",
    "comment": "interact", "like": "interact", "favorite": "interact",
    "block": "interact", "outsource": "interact",
    "confirm": "publish", "cancel": "publish",
    "bind": "chat", "group": "chat",
    "status": "account", "capabilities": "account", "enable": "account",
    "disable": "account", "runtime": "account", "task": "account",
}


def xhs_help(topic=""):
    key = str(topic or "").strip().lower()
    if not key:
        return "\n".join([
            "小红书指令帮助。用 /help xhs <类别> 或 /xhs <类别> help 查看用法。",
            *(f"/xhs {name} help — {title}" for name, (title, _) in _OWNER_HELP.items()),
        ])
    selected = _OWNER_HELP.get(_ALIASES.get(key, key))
    if selected is None:
        return "没有找到该小红书指令类别。发送 /xhs help 查看可用类别。"
    title, examples = selected
    lines = [title, *(f"/xhs {syntax} — {desc}" for syntax, desc in examples)]
    if key in ("publish", "interact", "comment", "like", "favorite", "confirm", "cancel"):
        lines.append("需要预览确认的操作，请在原私聊 90 秒内按提示确认或取消。")
    return "\n".join(lines)
