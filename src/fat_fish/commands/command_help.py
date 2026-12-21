"""Platform-neutral help generated from one catalog for both command spellings."""

from fat_fish.core.identity import Role
from fat_fish.commands.bili_help import bili_help


def render_help(name, actions):
    return "\n".join(f"/{name}{' ' + syntax if syntax else ''} — {description}"
                     for syntax, description in actions)


PERSONA = (
    ("list", "查看当前范围的人格条目及编号"),
    ("set [内容]", "用一条表达要求替换现有条目"),
    ("add [内容]", "追加表达要求"),
    ("edit [编号] [内容]", "修改 list 所示的指定条目"),
    ("remove [编号]", "删除 list 所示的指定条目"),
    ("reset", "清除当前范围的自定义表达要求"),
    ("undo", "撤销最近一次当前范围的人格变更"),
)
MEMORY_SEARCH = ("search [关键词]", "查询当前范围的长期记忆")
MEMORY_UPDATE = ("update [编号] [新内容]", "提交对本人记忆的事实更正")
MEMORY_DELETE = ("delete [编号]", "永久删除指定记忆，需确认")
MEMORY_SWITCH = (
    ("status", "查看当前范围是否启用长期记忆"),
    ("on", "启用当前范围长期记忆"),
    ("off", "暂停当前范围长期记忆"),
)
MEMORY_RESET = ("reset", "申请清除当前范围记忆，需在同一会话确认")
REMIND = (
    ("add [描述]", "用自然语言填写时间、循环和事项，由模型解析"),
    ("add-exact [时间] [循环] [事项]", "时间填 +30s 或台北时间 YYYY-MM-DDTHH:MM[:SS]；循环填 once、daily、weekly、monthly 或 every:30m"),
    ("list", "列出当前会话可管理的提醒"),
    ("show [编号]", "查看提醒详情和投递记录，编号取自 list"),
    ("time [编号] [时间]", "修改提醒时间"),
    ("text [编号] [内容]", "修改提醒事项"),
    ("pause [编号]", "暂停循环提醒"),
    ("resume [编号]", "恢复循环提醒"),
    ("delete [编号]", "删除指定提醒"),
)
BLOCKLIST = (
    ("list", "列出当前范围的黑名单"),
    ("add [账号]", "限制指定账号，群内可改为 @ 一名成员"),
    ("remove [账号]", "解除指定账号的限制，群内可改为 @ 一名成员"),
)
DESCRIPTIONS = {
    "panel": "获取本人面板一次性登录口令",
    "mode": "查看或切换使用模式",
    "help": "查看指令或指定类别的帮助", "role": "查看身份或管理权限",
    "memory": "管理当前范围的长期记忆", "groupmemory": "管理本群共享记忆",
    "confirm": "确认当前会话待办", "cancel": "取消当前会话待办",
    "history": "查看近期操作", "undo": "撤销近期操作",
    "naturalcommand": "查看或切换自然语言指令", "websearch": "查看或切换联网搜索",
    "persona": "管理当前会话人格", "globalpersona": "管理全局人格",
    "privatepersona": "管理本人私聊表达补充", "grouppersona": "管理本群表达补充",
    "groupsettings": "查看或设置本群插话冷却", "groupmode": "查看或切换本群回复模式",
    "whitelist": "查看或调整已授权的群", "blacklist": "查看或调整当前范围的黑名单",
    "globaladmin": "查看或管理全局管理员", "new": "开启新的私聊会话",
    "personal": "查看或调整私聊回复长度", "remind": "创建和管理当前会话的提醒",
    "invite": "生成跨平台绑定邀请码", "link": "绑定到发起邀请的身份", "unlink": "申请解除平台绑定",
    "owner": "验证主人身份",
    "bili": "查看 B 站探索、推荐、阅读、发布与互动指令",
    "xhs": "查看小红书账号、阅读、图文发布与互动指令",
    "work": "查看可以调用的 Windows 电脑功能",
}


def platform_memory_help(*, private, preferences, can_change=True):
    actions = (MEMORY_SEARCH, MEMORY_UPDATE, MEMORY_SWITCH[0])
    if can_change:
        actions += (("remember [内容]", "写入当前范围的长期记忆"), MEMORY_DELETE, MEMORY_RESET) + MEMORY_SWITCH[1:]
        actions += (("repair-card [卡片编号]", "请求后台修复内容卡"),)
    if private:
        actions += (("panel [授权码]", "私聊输入面板显示的授权码"),)
    return render_help("memory", actions)


def platform_help(private, admission, args, *, reminders, registry, global_features=None, platform=None,
                  work_enabled=False, daily=False):
    menus = {
        "help": (("", "列出当前会话的命令"), ("[命令]", "查看指定命令的子菜单")),
        "role": (("", "查看当前角色"),),
        "confirm": (("", "确认同一会话中未过期的操作，有多项时按提示选择编号"),),
        "cancel": (("", "取消同一会话中待确认的操作"),),
        "history": (("", "查看最近一次指令回执"), ("all", "列出近期的指令回执")),
        "undo": (("", "只尝试撤销你在当前会话的最近一次操作，跳过查询"), ("[命令]", "指定操作类别，例如 remind、persona 或 websearch")),
    }
    menus["mode"] = (("", "查看当前模式"),)
    if private and admission.role == Role.OWNER:
        from fat_fish.commands.xhs_help import xhs_help
        if args and args[0].lower().removeprefix("/") == "xhs":
            return xhs_help(args[1] if len(args) > 1 else "")
        menus["xhs"] = (("help", "查看小红书指令"),)
        menus["mode"] += (("daily", "使用日常模式"), ("developer", "使用开发者模式"))
    admin = admission.role >= Role.ADMIN
    moderator = admission.room_moderator
    trusted_group = not private and getattr(admission, "trusted_room", False)
    group_settings = moderator or trusted_group
    for name in ("naturalcommand", "websearch"):
        if (admission.role >= Role.MEMBER and (private or moderator or admin)
                or trusted_group):
            actions = (("", "查看当前会话的功能状态"),)
            if daily and name == "naturalcommand":
                menus[name] = (("", "日常模式下始终开启，切换到开发者模式后可调整"),)
                continue
            if private or group_settings:
                actions += (("[on|off]", "开启或关闭当前会话的功能，需要先开启全局功能"),)
            if name == "websearch" and (private or group_settings):
                actions += (("sources [on|off]", "查看或切换当前会话的网页检索来源显示"),)
            if admin:
                actions += (("global", "查看全局状态"), ("global [on|off]", "开启或关闭全局功能"))
            menus[name] = actions
    if reminders:
        menus["remind"] = REMIND
        if not private and moderator:
            menus["remind"] += (
                ("addto [账号] [描述]", "为指定群成员创建自然语言提醒"),
                ("addto-exact [账号] [时间] [循环] [事项]", "为指定群成员严格创建，时间和循环格式与 add-exact 相同"),
            )
    if private or group_settings:
        menus["persona"] = PERSONA
        menus["privatepersona" if private else "grouppersona"] = PERSONA
    if private:
        menus.update({
            "panel": (("", "获取本人管理面板一次性口令，有效期见私聊说明"),),
            "new": (("", "开启新私聊对话"),),
            "personal": (("", "查看当前回复长度"), ("[简短|标准|详细]", "调整私聊回复长度")),
            "invite": (("", "生成五分钟内有效的跨平台邀请码"),
                       ("bili <B站UID> [status|cancel]", "发起、查询或取消指定 B 站账号的验证")),
            "link": (("[邀请码]", "关联发起邀请的同一用户身份"),),
            "unlink": (("<平台>", "申请解除自己的平台绑定，例如 /unlink bili，随后使用 /confirm"),),
            "owner": (("", "发起主人验证"), ("[验证令牌]", "提交本次验证获得的令牌")),
        })
        if admin:
            menus["globalpersona"] = PERSONA
            menus["blacklist"] = BLOCKLIST
            menus["whitelist"] = (
                ("list", "查看授权群"),
                ("add [群号]", "授权当前平台指定群，默认仅 @ 回复"),
                ("remove [群号]", "停用指定群，可用 /undo whitelist 恢复"),
            )
            menus["globaladmin"] = (("list", "列出当前平台的全局管理员"),)
            menus["role"] += (("grant [平台] [实例] [账号] [member|admin|blocked]", "授予成员或限制角色，授予全局管理权需主人确认"),)
            if platform != "qq":
                menus["role"] += (
                    ("list [群号]", "查看群管理员"),
                    ("add [账号] [群号]", "申请授予群管理权限"),
                    ("remove [账号] [群号或 all]", "撤销一个群或当前机器人所有群的管理权限"),
                    ("set [账号] [admin|friend] [群号]", "设置群管理权限"),
                )
            if admission.role == Role.OWNER:
                menus["globaladmin"] += (("add [账号]", "授予全局管理员，需确认"), ("remove [账号]", "撤销全局管理员授权"))
                if platform == "qq":
                    menus["whitelist"] += (
                        ("trust list", "查看本 QQ 实例的可信群"),
                        ("trust add [群号]", "信任已授权的 QQ 群，需确认"),
                        ("trust remove [群号]", "直接取消信任，保留群白名单"),
                    )
    else:
        if admin:
            menus["whitelist"] = (("list", "查看授权群"),)
            if admission.role == Role.OWNER:
                menus["whitelist"] += (("add", "在本群 @机器人授权本群"), ("remove", "在本群 @机器人停用本群"))
                if platform == "qq":
                    menus["whitelist"] += (
                        ("trust add", "申请信任已授权的本群，并在本群确认。仅 @ 回复模式下，两条消息都需 @机器人"),
                        ("trust remove", "仅取消本群信任，保留群白名单。仅 @ 回复模式下需 @机器人"),
                    )
            if platform != "qq":
                menus["role"] += (
                    ("moderator-add [账号]", "任命本群 Bot 管理员，需确认，也可 @成员"),
                    ("moderator-remove [账号]", "直接撤销本群 Bot 管理员，也可 @成员"),
                )
        if group_settings:
            menus["groupmode"] = (
                ("", "查看本群回复模式，切换后可用 /undo groupmode 撤销"),
                ("mention", "仅在被 @ 时回复"),
                ("smart", "允许智能插话"),
            )
            menus["groupsettings"] = (("", "查看插话冷却"), ("cooldown [秒数]", "设置 30 至 1800 秒的插话冷却"))
        if moderator:
            menus["role"] += (("list", "查看本群管理权限"),)
            menus["blacklist"] = BLOCKLIST
    rendered = {name: render_help(name, actions) for name, actions in menus.items()}
    rendered["memory"] = platform_memory_help(private=private, preferences=True,
                                             can_change=private or moderator)
    if not private:
        rendered["groupmemory"] = rendered["memory"].replace("/memory", "/groupmemory")
    trusted_work = (not private and platform == "qq" and getattr(admission, "trusted_room", False)
                    and getattr(admission, "trusted_room_revision", None) and admission.role >= Role.VISITOR)
    if work_enabled and ((private and admin) or trusted_work):
        from fat_fish.work.commands import work_help

        role = "trusted_group" if trusted_work else "owner" if admission.role == Role.OWNER else "global_admin"
        if args and args[0].lower().removeprefix("/") == "work":
            return work_help(role, list(args[1:]))
        rendered["work"] = work_help(role, [])
    extensions = registry.help(admission)
    descriptions = DESCRIPTIONS
    if daily:
        descriptions = {**DESCRIPTIONS, "naturalcommand": "查看自然语言指令状态（日常模式始终开启）"}
    if not args and daily:
        names = ("new", "remind", "memory", "naturalcommand", "mode", "panel")
        return "\n".join([*(f"/{name} — {descriptions[name]}" for name in names if name in rendered),
                          "/help all — 查看当前可用的全部命令"])
    if list(args) == ["all"]:
        args = []
    if args:
        if args[0].lower().removeprefix("/") == "bili" and len(args) <= 2:
            return bili_help(private, admission.role == Role.OWNER, args[1].lower() if len(args) == 2 else None)
        if len(args) != 1:
            return render_help("help", menus["help"])
        name = args[0].lower().removeprefix("/")
        name = {"reminder": "remind", "webresearch": "websearch", "comfirm": "confirm"}.get(name, name)
        return extensions.get(name) or rendered.get(name) or "当前会话没有此命令帮助。"
    names = (*rendered, "bili") if private else tuple(rendered)
    return "\n".join([*(f"/{name} — {descriptions[name]}" for name in names), *extensions.values()])
