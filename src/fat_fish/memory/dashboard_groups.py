"""Discover authorized dashboard groups using current platform membership."""
import asyncio
import re

from fat_fish.communication.model import ChatKind, Conversation
from fat_fish.core.identity import Role
from .runtime import Scope


_GROUP_TIMEOUT = 3.0
_SCAN_TIMEOUT = 6.0


async def _qq_members(adapter, room, owners):
    if not all(re.fullmatch(r"[1-9][0-9]{0,18}", value) for value in (room.peer, room.bot)):
        return False
    client = adapter.get_client()

    async def member(subject):
        if not re.fullmatch(r"[1-9][0-9]{0,18}", subject):
            return False
        row = await client.call_action("get_group_member_info", group_id=int(room.peer),
                                       user_id=int(subject), self_id=int(room.bot), no_cache=True)
        return (isinstance(row, dict) and str(row.get("group_id")) == room.peer
                and str(row.get("user_id")) == subject and row.get("role") in {"owner", "admin", "member"})

    if await member(room.bot):
        for subject in owners:
            if await member(subject):
                return True
    return False


async def _lark_members(adapter, room, owners):
    # The user roster does not establish membership of the calling application.
    from lark_oapi.api.im.v1 import GetChatMembersRequest, IsInChatChatMembersRequest

    if (adapter.bot_open_id != room.bot or not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,120}", room.peer)):
        return False
    api = adapter.lark_api.im.v1.chat_members
    result = await api.ais_in_chat(IsInChatChatMembersRequest.builder().chat_id(room.peer).build())
    if not result.success() or result.data.is_in_chat is not True:
        return False
    token = None
    seen = set()
    while True:
        builder = GetChatMembersRequest.builder().chat_id(room.peer).member_id_type("open_id").page_size(100)
        if token:
            builder.page_token(token)
        result = await api.aget(builder.build())
        if not result.success() or not isinstance(result.data.items, list):
            return False
        if any(row.member_id_type == "open_id" and row.member_id in owners
               and re.fullmatch(r"ou_[A-Za-z0-9_-]{1,120}", row.member_id) for row in result.data.items):
            return True
        token = result.data.page_token
        if (result.data.has_more is not True or not isinstance(token, str) or not token or token in seen):
            return False
        seen.add(token)


def _candidates(runtime, address, bot, owner, principal):
    identities = runtime.identities
    accounts = identities.accounts_for(principal, address)
    result = []
    for peer in dict.fromkeys(identities.rooms_for_admin(owner, provider=address, bot=bot)):
        room = Conversation(address, bot, ChatKind.GROUP, peer, peer)
        subjects = {account.subject for account in accounts if account.subject != bot
                    and (admission := runtime.permissions.conversation(account, room))
                    and admission.role == Role.OWNER and admission.principal_id == principal}
        if subjects:
            result.append((room, subjects))
    return result


async def dashboard_groups(bridge) -> tuple[tuple[Scope, str], ...]:
    """Never reuse positive checks across requests or authorize from a cached room list."""
    try:
        async with asyncio.timeout(_SCAN_TIMEOUT):
            return await _discover(bridge)
    except Exception:
        return ()


async def _discover(bridge):
    runtime = bridge.gateway.communication()
    memory = bridge.runtime
    identities = runtime.identities
    revision = await asyncio.to_thread(identities.authorization_revision)
    owner = await asyncio.to_thread(identities.owner_account)
    if not owner or not memory or not memory.ready:
        return ()
    principal, role = await asyncio.to_thread(identities.resolve_principal, owner)
    if not principal or role != Role.OWNER:
        return ()
    semaphore = asyncio.Semaphore(4)

    async def verify(slot, room, subjects):
        try:
            async with semaphore, asyncio.timeout(_GROUP_TIMEOUT):
                provider = slot.provider
                scope = bridge.scope(room, principal)
                if not await memory.enabled(scope) or not await provider.healthy():
                    return None
                adapter = provider.context.platform_instance()
                qq = room.provider.platform == "qq"
                check = _qq_members if qq else _lark_members
                if not await check(adapter, room, subjects):
                    return None
                label = "QQ 群" if qq else "飞书群"
                return scope, f"{label} {room.peer}", adapter
        except Exception:
            return None

    jobs = []
    for address, slot in tuple(runtime.connections.items()):
        if (address.platform not in {"qq", "lark"} or not slot.enabled or slot.state != "running"
                or slot.provider.address != address):
            continue
        candidates = await asyncio.to_thread(_candidates, runtime, address, slot.provider.bot, owner, principal)
        jobs.extend((slot, slot.start_attempts, room, subjects) for room, subjects in candidates)
    results = await asyncio.gather(*(verify(slot, room, subjects) for slot, _, room, subjects in jobs))
    # Recheck early successes after slower rooms have finished their network requests.
    verified = [(result, job) for result, job in zip(results, jobs) if result]
    enabled = await asyncio.gather(*(memory.enabled(result[0]) for result, _ in verified))
    if (await asyncio.to_thread(identities.authorization_revision) != revision
            or bridge.gateway.communication() is not runtime or bridge.runtime is not memory or not memory.ready):
        return ()
    groups = []
    seen = {}
    for ((scope, label, adapter), (slot, attempt, room, _)), active in zip(verified, enabled):
        if (active and runtime.connections.get(room.provider) is slot and slot.enabled
                and slot.state == "running" and slot.start_attempts == attempt
                and slot.provider.bot == room.bot and slot.provider.context.platform_instance() is adapter):
            number = seen[label] = seen.get(label, 0) + 1
            groups.append((scope, label if number == 1 else f"{label}（{number}）"))
    return tuple(groups)
