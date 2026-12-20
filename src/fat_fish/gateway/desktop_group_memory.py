"""Group memory actions. Only return content to a single verified panel session."""

import asyncio
import hashlib
import secrets
import sqlite3
import time

from fat_fish.communication.model import key
from fat_fish.memory.dashboard_groups import _lark_members, _qq_members
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.gateway_runtime import _REPORTED
from fat_fish.memory.runtime import SourceEvent
from fat_fish.persona.chat_settings import LockedSetting


async def _present(runtime, actor, room):
    """Like the memory dashboard, require both the current bot and the operator to be in the room."""
    slot = runtime.connections.get(room.provider)
    if not slot or not slot.enabled or slot.state != "running" or actor.subject == room.bot:
        return False
    provider = slot.provider
    attempt = slot.start_attempts
    try:
        async with asyncio.timeout(4):
            if provider.bot != room.bot or not await provider.healthy():
                return False
            adapter = provider.context.platform_instance()
            verify = _qq_members if room.provider.platform == "qq" else _lark_members
            if not await verify(adapter, room, {actor.subject}):
                return False
            return (runtime.connections.get(room.provider) is slot and slot.enabled and slot.state == "running"
                    and slot.start_attempts == attempt and provider.context.platform_instance() is adapter)
    except Exception:
        return False


def _targets(gateway):
    targets = getattr(gateway, "_group_memory_targets", {})
    gateway._group_memory_targets = targets
    now = time.monotonic()
    for handle, (_, _, expires) in tuple(targets.items()):
        if expires <= now:
            targets.pop(handle)
    while len(targets) > 2048:
        targets.pop(next(iter(targets)))
    return targets


def _preview(gateway, actor, room, principal, request, scope, revision, authority, target):
    pending = getattr(gateway, "_desktop_group_memory", {})
    gateway._desktop_group_memory = pending
    now = time.monotonic()
    for ident, review in tuple(pending.items()):
        if review[-1] <= now:
            pending.pop(ident)
    kind, step = request.action.rsplit("-", 1)
    ident = principal, actor, room, kind
    if step == "review":
        pending[ident] = request.request_id, scope, revision, authority, target, now + 90
        return "请在 90 秒内确认永久删除，删除后无法撤销。"
    review = pending.get(ident)
    if not review or review[:4] != (request.command[4], scope, revision, authority):
        raise PermissionError("Review expired or changed")
    pending.pop(ident)
    return "已取消删除。" if step == "cancel" else review[4]


async def apply(gateway, runtime, request, actor, room, principal, allowed):
    try:
        return await _apply(gateway, runtime, request, actor, room, principal, allowed)
    except PermissionError:
        raise
    except (RuntimeError, LookupError, OSError, sqlite3.Error):
        return LockedSetting("群记忆服务暂不可用，请稍后重新核对。")


async def _apply(gateway, runtime, request, actor, room, principal, allowed):
    bridge = getattr(gateway, "memory_bridge", None)
    engine = getattr(bridge, "runtime", None)
    if not engine or not engine.ready or not bridge.options():
        return LockedSetting("长期记忆当前不可用。")
    scope = bridge.scope(room, principal)
    action, value = request.action, request.command[4]
    authority = await asyncio.to_thread(runtime.identities.authorization_revision)

    def current():
        return (allowed() and bridge.runtime is engine and engine.ready and bridge.options()
                and runtime.identities.authorization_revision() == authority and bridge.scope(room, principal) == scope)

    if scope.kind != "group" or scope.owner != room.storage_key or not await asyncio.to_thread(current):
        raise PermissionError("Group changed")
    if action == "memory":
        if value != "status":
            await engine.set_enabled(scope, value == "on")
        enabled = await engine.enabled(scope)
        if not await asyncio.to_thread(current):
            raise PermissionError("Authorization changed")
        if value != "status" and enabled != (value == "on"):
            return LockedSetting("群记忆状态未更改。")
        return "本群长期记忆已开启。" if enabled else "本群长期记忆已暂停。"

    if not await _present(runtime, actor, room):
        return LockedSetting("无法核实你和机器人都在本群，请在群内操作。")
    if not await engine.enabled(scope):
        return LockedSetting("本群长期记忆已暂停。")
    policy = await asyncio.to_thread(engine._policy, scope.namespace)
    if not policy or not policy["enabled"] or not await asyncio.to_thread(current):
        raise PermissionError("Scope changed")
    revision = policy["revision"]
    context = principal, actor, scope, revision, authority
    if action == "memory-search":
        # Follow the group command's recall policy. A correction changes the opt-in revision.
        # Do not reuse the owner's read-only cross-group publication dashboard here.
        evidence = await engine.recall(value, (scope,), require_keywords=True)
        if not await engine.evidence_active(evidence) or not await asyncio.to_thread(current):
            raise PermissionError("Scope changed")
        targets, lines = _targets(gateway), []
        for item in evidence[:6]:
            if (item.scope != scope.namespace or item.revision != revision or item.card_id
                    or sensitive_information(item.text)):
                continue
            handle = secrets.token_hex(12)
            targets[handle] = context, item.memory_id, time.monotonic() + 600
            lines.append(handle + " · 群聊记录 · " + " ".join(item.text.split())[:240])
        return "\n".join(lines) or "没有找到相关内容。"

    target = None
    if action in {"memory-update", "memory-delete-review"}:
        binding = _targets(gateway).get(value)
        if not binding or binding[0] != context:
            return LockedSetting("记忆已变化或不可见，请重新检索。")
        target = binding[1]
        if (await asyncio.to_thread(engine.visible_revision, scope, target) != revision
                or not await asyncio.to_thread(current)):
            return LockedSetting("记忆已变化或不可见，请重新检索。")

    if action in {"memory-update", "memory-remember"}:
        text = request.command[-1]
        if _REPORTED.search(text) or sensitive_information(text):
            return LockedSetting("请仅填写本人明确且不含敏感信息的事实。")
        ref = key(room.storage_key, actor.subject)
        ident = hashlib.sha256(key("panel-group-memory", ref, request.request_id).encode()).hexdigest()
        event = SourceEvent(ident, scope, text, principal, role="confirmed", occurred_at=time.time(),
                            source_ref=ident, authorization_ref=ref,
                            source_kind="chat" if action == "memory-update" else "explicit_fact")
        if action == "memory-update":
            status = await engine.correct(scope, target, event, expected_revision=revision)
        else:
            status = await engine.submit(event)
        if status not in {"accepted", "duplicate"}:
            return LockedSetting("未受理更改。只能更正本人写入且仍可见的事实。")
        return "已提交群记忆，请稍后重新检索。"

    target = _preview(gateway, actor, room, principal, request, scope, revision, authority, target)
    if request.action.endswith(("-review", "-cancel")):
        return target
    if not await asyncio.to_thread(current):
        raise PermissionError("Scope changed")
    if action == "memory-delete-confirm" and target:
        result = await engine.erase(scope, memory_id=target, expected_revision=revision)
    elif action == "memory-reset-confirm" and target is None:
        result = await engine.erase(scope)
    else:
        raise PermissionError("Invalid removal target")
    if result != "blocked":
        return LockedSetting("记忆已变化，请重新检索。")
    return "已提交删除，该记忆已停止召回。" if target else "已清空本群长期记忆。"
