"""Panel projections. Re-resolve the current principal and exact room on each change."""
import asyncio
from contextlib import nullcontext
import sqlite3
import time

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, key
from fat_fish.core.identity import Role
from fat_fish.participation.participation import DEFAULT_COOLDOWN
from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.work.protocol import ACTIONS, STATES
from fat_fish.work.security import Requester


from . import desktop_chat


def _admit(runtime, principal, actor, room, role=Role.OWNER):
    admission = runtime.permissions.conversation(actor, room)
    if not admission or admission.principal_id != principal or admission.role != role:
        return None
    if room.kind == ChatKind.GROUP and not runtime.permissions.can_moderate(admission):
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


def _group(runtime, settings, actor, room, admission):
    scope = room.storage_key
    note = settings.get("group_persona_notes", {}).get(scope, "")
    entry = {
        "id": room.peer, "name": "", "editable": True,
        "mode": admission.mode, "cooldown": settings.get("cooldowns", {}).get(scope, DEFAULT_COOLDOWN),
        "web": settings.get("webresearch", {}).get(scope, True) is True,
        "sources": settings.get("websearch_sources", {}).get(scope, True) is True,
        "commands": settings.get("naturalcommand", {}).get(scope, True) is True,
        "personaRows": desktop_chat.rows(settings, "group:" + scope, note),
        "blocked": runtime.identities.room_blocked_accounts(actor, room),
    }
    if room.provider.platform == "qq" and admission.role == Role.OWNER:
        entry["trusted"] = admission.trusted_room
    if room.provider.platform == "lark":
        entry["moderators"] = runtime.identities.room_moderators(actor, room)
        entry["canAssign"] = admission.role >= Role.ADMIN
    return entry


def project(gateway, runtime, owner, principal, address, slot, settings):
    accounts = runtime.identities.accounts_for(principal, address)
    actor = accounts[0] if len(accounts) == 1 else None
    groups, tasks = [], []
    bot = slot.provider.bot
    for subject in runtime.identities.rooms_for_admin(owner, provider=address, bot=bot):
        room = Conversation(address, bot, ChatKind.GROUP, subject, subject)
        admission = actor and _admit(runtime, principal, actor, room)
        groups.append(_group(runtime, settings, actor, room, admission) if admission else
                      {"id": subject, "name": "", "editable": False})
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
    return {"ownerBound": bool(actor), "ownerAccounts": len(accounts), "groups": groups, "canWhitelist": True}, tasks


def _target(runtime, principal, platform, subject, role):
    for address, slot in runtime.connections.copy().items():
        if (slot.enabled and address.platform in {"qq", "lark"}
                and key(address.platform, address.instance) == platform):
            accounts = runtime.identities.accounts_for(principal, address)
            room = Conversation(address, slot.provider.bot, ChatKind.GROUP, subject, subject)
            if len(accounts) == 1:
                admission = _admit(runtime, principal, accounts[0], room, role)
                if admission:
                    return accounts[0], room, admission
    raise PermissionError("No unique moderator for this admitted group")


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

    return await _apply_group(gateway, runtime, request, principal, Role.OWNER, still_owner)


async def _apply_group(gateway, runtime, request, principal, role, authorized):
    _, action, platform, subject, value, *extra = request.command

    def resolve():
        return _target(runtime, principal, platform, subject, role)

    actor, room, admission = await asyncio.to_thread(resolve)

    def allowed():
        return authorized() and resolve() == (actor, room, admission)

    if action.startswith("trust-"):
        if role != Role.OWNER or room.provider.platform != "qq" or not await asyncio.to_thread(allowed):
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

    if not await asyncio.to_thread(allowed):
        raise PermissionError("Authorization changed")
    if action.startswith("persona-"):
        words = ("/grouppersona", action.removeprefix("persona-"), value, *extra)
        message = MessageEvent(room, actor, request.request_id, 0, " ".join(words))
        return await asyncio.to_thread(desktop_chat.command, gateway, runtime, message, admission, allowed)
    if action in {"block-add", "block-remove"}:
        await asyncio.to_thread(runtime.identities.change_room_block, actor, room, Account(room.provider, value),
                                blocked=action == "block-add", undo_scope=room.storage_key)
        return "本群黑名单已更新。"
    if action.startswith("moderator-"):
        if room.provider.platform != "lark" or role < Role.ADMIN:
            raise PermissionError("Global administrator on Feishu required")
        return await _moderator(gateway, runtime, request, principal, actor, room, value, allowed)
    if action == "memory" or action.startswith("memory-"):
        from .desktop_group_memory import apply as group_memory
        return await group_memory(gateway, runtime, request, actor, room, principal, allowed)
    if action == "mode":
        await asyncio.to_thread(runtime.identities.change_room_mode, actor, room, value, undo_scope=room.storage_key)
        gateway.participation.rooms.pop((room.storage_key, 0), None)
        return "群回复模式已保存。"

    feature = {"cooldown": "groupsettings cooldown", "web": "webresearch",
               "commands": "naturalcommand", "sources": "webresearch sources"}[action]
    message = MessageEvent(room, actor, request.request_id, 0, f"/{feature} {value}")
    result = await asyncio.to_thread(desktop_chat.command, gateway, runtime, message, admission, allowed)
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


async def _moderator(gateway, runtime, request, principal, actor, room, value, allowed):
    pending = getattr(gateway, "_desktop_moderators", {})
    gateway._desktop_moderators = pending
    key_ = principal, actor, room
    now = time.monotonic()
    for scope, (_, _, _, expires) in tuple(pending.items()):
        if expires <= now:
            pending.pop(scope)
    if request.action == "moderator-review":
        revision = await asyncio.to_thread(runtime.identities.authorization_revision)
        pending[key_] = request.request_id, Account(room.provider, value), revision, now + 90
        return "将允许该成员管理本群设置和群记忆。请在 90 秒内确认。"
    if request.action == "moderator-remove":
        pending.pop(key_, None)
        target, expected, grant = Account(room.provider, value), None, False
    else:
        review = pending.get(key_)
        if not review or review[0] != value:
            raise PermissionError("Expired or changed moderator request")
        pending.pop(key_)
        if request.action == "moderator-cancel":
            return "已取消，本群管理员未变更。"
        if request.action != "moderator-confirm":
            raise PermissionError("Moderator confirmation required")
        target, expected, grant = review[1], review[2], True
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Authorization changed")
    await asyncio.to_thread(runtime.identities.change_room_moderator, actor, room, target, grant=grant,
                            from_global=True, expected=expected, undo_scope=room.storage_key)
    return "本群管理员已更新。"


def _identity(runtime, actor):
    principal, role = runtime.identities.resolve_principal(actor)
    if not principal or role == Role.BLOCKED:
        raise PermissionError("Verified member required")
    if isinstance(actor, Account):
        slot = runtime.connections.get(actor.provider)
        if not slot or not slot.enabled:
            raise PermissionError("Provider unavailable")
        if actor.provider.platform == "bilibili":
            # Polling grants exist only while a message is being delivered. Recheck the
            # underlying DM authorization when redeeming the code outside that turn.
            route = runtime.identity_binding_routes.get("bilibili")
            room = Conversation(actor.provider, slot.provider.bot, ChatKind.PRIVATE, actor.subject, "dm")
            if not route or not route.memory_authorized(runtime, actor, room, principal):
                raise PermissionError("Private authorization withdrawn")
        else:
            room = Conversation(actor.provider, slot.provider.bot, ChatKind.PRIVATE, actor.subject, actor.subject)
            admission = runtime.permissions.conversation(actor, room)
            if not admission or admission.principal_id != principal:
                raise PermissionError("Private admission required")
            # QQ friends can be effective members with a persistent visitor role.
            role = admission.role
    if role < Role.MEMBER:
        raise PermissionError("Verified member required")
    return principal, Role(role)


def member_role(runtime, actor):
    """Resolve the bound account on the trusted side of the session."""
    return _identity(runtime, actor)[1].name.lower()


def _bound(runtime, principal, platform):
    for address, slot in runtime.connections.copy().items():
        if (slot.enabled and address.platform in {"qq", "lark"}
                and key(address.platform, address.instance) == platform):
            accounts = runtime.identities.accounts_for(principal, address)
            if len(accounts) == 1:
                return accounts[0], slot.provider
    raise PermissionError("No unique account for this platform")


async def _moderation_scope(runtime, provider, account, room, role):
    # A trusted group lets participants adjust some chat options in-channel.
    # It never grants panel visibility. Native moderator checks must be live.
    if role >= Role.ADMIN:
        return nullcontext()
    if room.provider.platform == "lark":
        admission = await asyncio.to_thread(runtime.permissions.conversation, account, room)
        if admission and admission.room_moderator:
            return nullcontext()
        check = getattr(provider, "panel_moderator", None)
        if check:
            try:
                if await asyncio.wait_for(check(account, room), 4) is True:
                    slot = runtime.connections.get(room.provider)
                    expires = time.monotonic() + 15

                    def valid():
                        return (time.monotonic() < expires and slot and slot.enabled and slot.provider is provider
                                and slot is runtime.connections.get(room.provider) and provider.bot == room.bot)

                    return runtime.identities.verified_lark_moderator(account, room, valid)
            except Exception:
                pass
        return None
    try:
        await asyncio.wait_for(provider.refresh_delivery_access(account, room, runtime.identities, delegated=True), 4)
    except Exception:
        # A timeout may leave an older cached grant. Do not consult it.
        return None
    return nullcontext()


async def member_snapshot(gateway, runtime, actor, *, moderators=True):
    """Build the public view from the requesting principal, never by redacting owner state."""
    principal, role = await asyncio.to_thread(_identity, runtime, actor)
    settings = await asyncio.to_thread(gateway.chat_settings.read)
    chat = desktop_chat.values(settings, principal, role)
    chat["platforms"] = []
    if not moderators and role == Role.MEMBER:
        return {"role": "member", "chat": chat}
    limit = asyncio.Semaphore(4)

    async def project_one(account, provider, subject):
        room = Conversation(account.provider, provider.bot, ChatKind.GROUP, subject, subject)
        async with limit:
            scope = await _moderation_scope(runtime, provider, account, room, role)
            if scope is None:
                return None
            with scope:
                admission = await asyncio.to_thread(_admit, runtime, principal, account, room, role)
                if not admission:
                    return None
                entry = await asyncio.to_thread(_group, runtime, settings, account, room, admission)
            labels = getattr(gateway, "_desktop_list_names", {}).get(account.provider)
            if labels:
                entry["name"] = " ".join(str(labels[3].get(subject, "")).split())[:80]
            return entry

    for address, slot in runtime.connections.copy().items():
        if not slot.enabled or address.platform not in {"qq", "lark"}:
            continue
        platform = key(address.platform, address.instance)
        try:
            account, provider = await asyncio.to_thread(_bound, runtime, principal, platform)
        except PermissionError:
            continue
        candidates = await asyncio.to_thread(runtime.identities._moderation_candidates, account, bot=provider.bot)
        entries = await asyncio.gather(*(project_one(account, provider, subject) for subject in candidates))
        groups = [entry for entry in entries if entry]
        if not groups and role < Role.ADMIN:
            continue
        if (account, provider) != await asyncio.to_thread(_bound, runtime, principal, platform):
            raise PermissionError("Platform changed")
        chat["platforms"].append({"key": platform, "label": "QQ" if address.platform == "qq" else "飞书",
                                  "groups": groups, "canWhitelist": role >= Role.ADMIN})
    if (principal, role) != await asyncio.to_thread(_identity, runtime, actor):
        raise PermissionError("Identity changed")
    return {"role": role.name.lower(), "chat": chat}


async def member_apply(gateway, runtime, actor, request, allowed):
    """Actor comes only from the signed-in session. Reject everything outside this view."""
    principal, role = await asyncio.to_thread(_identity, runtime, actor)

    def current():
        return allowed() and _identity(runtime, actor) == (principal, role)

    if not await asyncio.to_thread(current):
        raise PermissionError("Session ended")
    if request.section == "chat":
        return await desktop_chat.apply(gateway, runtime, request, actor, principal, role, current)
    if request.section not in {"group", "platform-access"}:
        raise PermissionError("Unsupported member action")
    section, action, platform, *args = request.command
    account, provider = await asyncio.to_thread(_bound, runtime, principal, platform)

    def bound():
        return current() and _bound(runtime, principal, platform) == (account, provider)

    if section == "platform-access":
        if role < Role.ADMIN or args[0] != "groups" or action not in {"add", "remove"}:
            raise PermissionError("Global administrator required")
        room = Conversation(account.provider, provider.bot, ChatKind.GROUP, args[1], args[1])
        if not await asyncio.to_thread(bound):
            raise PermissionError("Session ended")
        await asyncio.to_thread(runtime.identities.change_room_admission, account, room, grant=action == "add")
        return "群白名单已更新。"

    room = Conversation(account.provider, provider.bot, ChatKind.GROUP, args[0], args[0])
    if not await asyncio.to_thread(runtime.identities.room_whitelisted, room.storage_key):
        raise PermissionError("Group unavailable")
    scope = await _moderation_scope(runtime, provider, account, room, role)
    if scope is None:
        raise PermissionError("Group unavailable")
    with scope:
        return await _apply_group(gateway, runtime, request, principal, role, bound)
