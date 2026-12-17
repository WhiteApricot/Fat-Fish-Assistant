"""Owner-scoped desktop projections; re-resolve account and room on every change."""
import asyncio
import sqlite3
import time
from types import SimpleNamespace

from fat_fish.communication.model import ChatKind, Conversation, MessageEvent, key
from fat_fish.core.identity import Role
from fat_fish.participation.participation import DEFAULT_COOLDOWN
from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.work.protocol import ACTIONS, STATES
from fat_fish.work.security import Requester


def _admit(runtime, principal, actor, room):
    admission = runtime.permissions.conversation(actor, room)
    if not admission or admission.principal_id != principal or admission.role != Role.OWNER:
        return None
    if room.kind == ChatKind.GROUP and not runtime.permissions.can_manage_group_settings(admission):
        return None
    return admission


def _requester(runtime, principal, actor, bot):
    room = Conversation(actor.provider, bot, ChatKind.PRIVATE, actor.subject, actor.subject)
    admission = _admit(runtime, principal, actor, room)
    if admission:
        return Requester.from_conversation(admission, actor, room)


def _cancelable(service, row):
    link = service.transport.link
    return bool(link and link.worker_id == row["worker_id"] and row["id"] not in service.cancel_requests
                and row["state"] in {"submitted", "queued", "running", "waiting_input", "waiting_approval", "paused"})


def project(gateway, runtime, owner, principal, address, slot, settings):
    accounts = runtime.identities.accounts_for(principal, address)
    actor = accounts[0] if len(accounts) == 1 else None
    groups, tasks = [], []
    bot = slot.provider.bot
    for subject in runtime.identities.rooms_for_admin(owner, provider=address, bot=bot):
        room = Conversation(address, bot, ChatKind.GROUP, subject, subject)
        admission = actor and _admit(runtime, principal, actor, room)
        entry = {"id": subject, "name": "", "editable": bool(admission)}
        if admission:
            scope = room.storage_key
            if address.platform == "qq":
                entry["trusted"] = admission.trusted_room
            entry.update(mode=admission.mode, cooldown=settings.get("cooldowns", {}).get(scope, DEFAULT_COOLDOWN),
                         web=settings.get("webresearch", {}).get(scope, True) is True,
                         sources=settings.get("websearch_sources", {}).get(scope, True) is True,
                         commands=settings.get("naturalcommand", {}).get(scope, True) is True)
        groups.append(entry)
    service = getattr(gateway, "_work_service", None)
    requester = actor and service and _requester(runtime, principal, actor, bot)
    if requester:
        try:
            rows = service.store.list_for(requester)
        except sqlite3.Error:
            rows = []
        for row in rows:
            if row["action"] in ACTIONS and row["state"] in STATES | {"pending_submit", "submitted", "rejected"}:
                tasks.append({"id": row["id"], "platform": address.platform, "created": row["created"],
                              "action": row["action"], "state": row["state"], "canCancel": _cancelable(service, row)})
    return {"ownerBound": bool(actor), "ownerAccounts": len(accounts), "groups": groups}, tasks


def _target(runtime, principal, platform, subject):
    for address, slot in runtime.connections.copy().items():
        if (slot.enabled and address.platform in {"qq", "lark"}
                and key(address.platform, address.instance) == platform):
            accounts = runtime.identities.accounts_for(principal, address)
            room = Conversation(address, slot.provider.bot, ChatKind.GROUP, subject, subject)
            if len(accounts) == 1:
                admission = _admit(runtime, principal, accounts[0], room)
                if admission:
                    return accounts[0], room, admission
    raise PermissionError("No unique owner for this admitted group")


async def _cancel(service, runtime, principal, task_id, still_owner):
    if not service:
        raise ValueError("Work unavailable")
    row = await asyncio.to_thread(service.store.get, task_id)
    if not row or not _cancelable(service, row):
        raise ValueError("Task unavailable")
    for address, slot in runtime.connections.copy().items():
        if not slot.enabled or address.platform not in {"qq", "lark"}:
            continue
        accounts = await asyncio.to_thread(runtime.identities.accounts_for, principal, address)
        if len(accounts) != 1 or accounts[0].storage_key != row["account"]:
            continue
        requester = await asyncio.to_thread(_requester, runtime, principal, accounts[0], slot.provider.bot)
        if (not requester or requester.conversation != row["conversation"] or row["role"] != "owner"
                or row["principal"] != principal or not await asyncio.to_thread(still_owner)):
            break
        try:
            await service.control(requester, task_id, "task.cancel")
        except (OSError, TimeoutError) as exc:
            raise ValueError("Worker unavailable") from exc
        return "已请求取消，请刷新任务状态确认结果。"
    raise PermissionError("Task outside current owner scope")


async def apply(gateway, runtime, request, principal, still_owner):
    if not await asyncio.to_thread(still_owner):
        raise PermissionError("Owner changed")
    if request.section == "task":
        return await _cancel(gateway._work_service, runtime, principal, request.command[2], still_owner)

    _, action, platform, subject, value = request.command
    def resolve():
        return _target(runtime, principal, platform, subject)

    actor, room, admission = await asyncio.to_thread(resolve)

    def allowed():
        return still_owner() and resolve() == (actor, room, admission)

    if action.startswith("trust-"):
        if room.provider.platform != "qq" or not await asyncio.to_thread(allowed):
            raise PermissionError("QQ owner required")
        pending = getattr(gateway, "_desktop_trust", None)
        gateway._desktop_trust = None
        if action == "trust-review":
            admitted, revision, epoch = await asyncio.to_thread(runtime.identities.trusted_room_status, actor, room)
            grant = value == "on"
            if not admitted or bool(revision) == grant:
                raise PermissionError("Group changed")
            gateway._desktop_trust = (request.request_id, principal, actor, room, grant, (revision, epoch),
                                      time.monotonic() + 90)
            return "请核对群号及授权范围，90 秒内确认。"
        if not pending or pending[:4] != (value, principal, actor, room) or time.monotonic() >= pending[6]:
            raise PermissionError("Expired or changed trust request")
        if action == "trust-cancel":
            return "已取消，群聊权限未改变。"
        if action != "trust-confirm" or not await asyncio.to_thread(allowed):
            raise PermissionError("Group changed")
        await asyncio.to_thread(runtime.identities.change_room_trust, actor, room,
                                trusted=pending[4], expected=pending[5], undo_scope=room.storage_key)
        return "已设为受信任的 QQ 群。" if pending[4] else "已取消信任，保留群白名单和回复模式。"

    if action == "mode":
        if not await asyncio.to_thread(allowed):
            raise PermissionError("Group changed")
        await asyncio.to_thread(runtime.identities.change_room_mode, actor, room, value, undo_scope=room.storage_key)
        gateway.participation.rooms.pop((room.storage_key, 0), None)
        return "群回复模式已保存。"

    feature = {"cooldown": "groupsettings cooldown", "web": "webresearch",
               "commands": "naturalcommand", "sources": "webresearch sources"}[action]
    message = MessageEvent(room, actor, request.request_id, 0, f"/{feature} {value}")
    result = await asyncio.to_thread(gateway.chat_settings.command, SimpleNamespace(set_extra=lambda *_: None),
                                     message, admission, runtime.permissions, allowed)
    settings = await asyncio.to_thread(gateway.chat_settings.read)
    if action == "commands" and settings.daily:
        return LockedSetting("日常模式下自然语言指令始终开启。")
    field = {"cooldown": "cooldowns", "web": "webresearch",
             "commands": "naturalcommand", "sources": "websearch_sources"}[action]
    if (not await asyncio.to_thread(allowed)
            or action in {"web", "commands"} and not settings.features().get(field)
            or settings.get(field, {}).get(room.storage_key) != (int(value) if action == "cooldown" else value == "on")):
        raise ValueError("Group preference not applied")
    return result
