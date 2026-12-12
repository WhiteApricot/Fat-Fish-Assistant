"""Bind native session sends to checked replies or a single scheduled operation.

Only trusted host code creates scopes. These protect routing, not arbitrary Python
execution. A copied context must not keep a completed turn alive.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from fat_fish.communication.model import Outgoing


@dataclass
class _Binding:
    origin: str
    submit: object
    active: bool = True


_scope = ContextVar("ffa_native_delivery", default=None)
_transport = ContextVar("ffa_platform_submit", default=None)


@contextmanager
def _bind(origin, submit):
    binding = _Binding(origin, submit)
    token = _scope.set(binding)
    try:
        yield
    finally:
        binding.active = False
        _scope.reset(token)


def reply_scope(event, allowed):
    # Capture the gateway's checked closure, never re-read event.send after teardown.
    send = event.send
    origin = event.unified_msg_origin

    async def reply(chain):
        if (event.unified_msg_origin != origin or not allowed()
                or event.get_extra("_ffa_reply_superseded", False)):
            raise PermissionError("Native reply is no longer authorized")
        return await send(chain) is not False

    return _bind(origin, reply)


def push_scope(runtime, actor, target, operation_id, recheck):
    """Trusted scheduler binds the original target before invoking plugin code."""
    slot = runtime.connections[target.provider]
    origin = slot.provider.outbound_origin(target)
    if not origin or slot.provider.bot != target.bot or not callable(recheck):
        raise PermissionError("Missing verified push route")
    consumed = False

    def current():
        return (runtime.connections.get(target.provider) is slot
                and slot.provider.bot == target.bot
                and slot.provider.outbound_origin(target) == origin and recheck())

    async def push(chain):
        nonlocal consumed
        from astrbot.api.message_components import Plain
        parts = tuple(chain.chain)
        if consumed or not current():
            raise PermissionError("Expired push authorization")
        if not parts or any(not isinstance(part, Plain) for part in parts):
            raise ValueError("A scheduled native push requires plain text")
        outgoing = Outgoing("".join(part.text for part in parts))
        consumed = True
        return await runtime.send(actor, target, outgoing, operation_id,
                                  proactive=True, recheck=current)

    return _bind(origin, push)


async def send_authorized(send_native, origin, message):
    """Allow only the exact chain submitted by CommunicationRuntime through."""
    permit = [asyncio.current_task(), origin, message]
    token = _transport.set(permit)
    try:
        return await send_native(origin, message)
    finally:
        permit.clear()
        _transport.reset(token)


async def route_session(platform, session, message):
    """Return None for a trusted transport continuation, bool for routed calls."""
    origin = str(session)
    if session.platform_name != platform.meta().id or session.platform_id != session.platform_name:
        raise PermissionError("Mismatched native platform")
    permit = _transport.get()
    if (permit and permit[0] is asyncio.current_task() and permit[1] == origin
            and permit[2] is message):
        permit.clear()
        return None
    binding = _scope.get()
    if binding is None or not binding.active or binding.origin != origin:
        raise PermissionError("No authorization for this native destination")
    return await binding.submit(message)
