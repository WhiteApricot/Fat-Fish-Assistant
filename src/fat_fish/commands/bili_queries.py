"""Natural Bilibili queries. Only the exact status forms are lookup-safe."""
import re


def login_query(text):
    """Disambiguate a standalone account check from search and task progress."""
    return bool(re.fullmatch(
        r"(?:请|麻烦)?(?:帮我|替我|给我)?(?:查一下|查查|查询|查看|看看|确认|核实|检查)(?:一下)?"
        r"(?:现在|当前)?(?:肥鱼助手|机器人|你的?)?(?:的)?(?:B站|哔哩哔哩|bilibili)"
        r"(?:账号)?(?:的)?(?:登录状态|是否已?登录|登录是否有效)"
        r"(?:[，,。]?(?:不要|不用|无需|别)(?:更改|修改|改动|改)(?:任何)?设置)?[。！？?!]*",
        re.sub(r"\s+", "", text), re.IGNORECASE,
    ))


_STATUS = (
    (), ("help",), ("interact",), ("policy",), ("schedule",), ("schedule", "owner"),
    ("daily-recommendation",), ("recommend", "status"), ("results",), ("status",), ("login-status",),
    ("interest", "mine"), ("interest", "bot"), ("reply-policy",),
)
_READS = {
    "search": {2}, "read": {2}, "related": {2}, "creator": {2},
    "comments": {2, 3, 4}, "thread": {3, 4}, "subtitles": {2, 3, 4, 6},
}


def is_bili_lookup(args):
    return args in _STATUS or (len(args) == 2 and (args[1] == "help" or args[0] in {"access", "status"}))


def natural_bili_routes():
    routes = {name: set(counts) for name, counts in _READS.items()}
    for args in (*_STATUS, ("status", "id"), ("access", "uid"), ("results", "next")):
        routes.setdefault(args[0] if args else "", set()).add(len(args))
    return routes


def query_issue(args, original):
    if args == ("recommend",):
        return "要从已读内容中推荐一条，请在原私聊发送 /bili recommend，以便核对送达结果。"
    if not (is_bili_lookup(args) or args in {("results", "next"), ("results", "retry")}
            or args and len(args) in _READS.get(args[0], ())):
        return "这项操作未执行。请在已认证的私聊使用显式指令，发送 /bili help 查看用法和确认步骤。"
    if not args or args in _STATUS or args[0] == "results" or args == ("creator", "next"):
        return None
    if args[0] == "search":
        if args[1].casefold() not in original.casefold():
            return "请在本条消息中写明要搜索的 B 站关键词。"
    elif args[0] in {"read", "related", "creator", "status", "access", "comments", "thread", "subtitles"}:
        targets = args[1:3] if args[0] == "thread" else args[1:2]
        for target in targets:
            if target.startswith(("https://", "http://")):
                if target not in (url.rstrip("。，！？,;!?") for url in re.findall(r"https?://[^\s，。！？]+", original)):
                    return "请在本条消息中提供完整的 B 站目标链接。"
            elif not re.search(r"(?<![A-Za-z0-9_-])" + re.escape(target) + r"(?![A-Za-z0-9_-])", original):
                return "请在本条消息中提供要查询的准确编号或链接。"
    return None
