"""Owner-private slash controls for the paired device's live feature switches."""
import asyncio

from .context import WorkClarification
from .protocol import SETTING_KEYS
from .security import Requester

HELP = (
    "主人私聊发送 /work features 查看设备功能列表。\n"
    "/work features screen.capture status 查询截图开关，换成 on 开启，off 关闭。"
    "可将 screen.capture 换成列表中的其他功能标识。\n"
    "开关与 Windows 设备和管理面板同步。功能不可用时请检查设备配置及上级开关。"
    "暂停状态仅可在电脑上更改。"
)


def _line(item):
    status = "不可用" if not item["available"] else "已开启" if item["enabled"] else "已关闭"
    return f'{item["label"]} {item["key"]} · {status}'


def _list(settings):
    groups = {}
    for item in settings["features"]:
        groups.setdefault(item["group"], []).append(_line(item))
    title = "Windows 设备已暂停" if settings["paused"] else "Windows 设备已连接"
    sections = ["【" + group + "】\n" + "\n".join(lines) for group, lines in groups.items()]
    hint = "开关用法见 /help work features。不可用时请检查设备配置或上级开关。"
    return "\n\n".join([title, *sections, hint])


async def manage(service, runtime, message, requester, args, natural):
    if requester.role != "owner":
        raise PermissionError("Owner private chat required")
    if natural or message.text.strip().split() != ["/work", *args]:
        return WorkClarification("请在主人私聊中直接发送 /work features 查看设备功能。")

    def allowed():
        return Requester.from_admission(runtime.authorize(message), message) == requester

    tail = args[1:]
    if tail and tail[0] in {"list", "status"} and len(tail) == 1:
        tail = []
    if (len(tail) > 2 or tail and tail[0] not in SETTING_KEYS
            or len(tail) == 2 and tail[1] not in {"on", "off", "status"}):
        return WorkClarification(HELP)
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Owner changed")
    settings = service.transport.settings_snapshot()
    if not settings:
        return WorkClarification("尚未收到设备功能列表。请检查 Windows 设备是否已连接并支持功能同步。")
    if not tail:
        return _list(settings)
    key = tail[0]
    item = next((row for row in settings["features"] if row["key"] == key), None)
    if item is None:
        return WorkClarification("设备未提供该功能。请发送 /work features 查看当前列表。")
    if len(tail) == 1 or tail[1] == "status":
        return _line(item)
    if not item["available"]:
        return WorkClarification(_line(item) + "。请检查设备配置或上级开关。")
    enabled = tail[1] == "on"
    if not await service.transport.configure_feature(key, enabled, settings["revision"], allowed):
        return WorkClarification("设备未确认更改。请发送 /work features 查看最新状态。")
    return _line(dict(item, enabled=enabled)) + "（设备已确认）"
