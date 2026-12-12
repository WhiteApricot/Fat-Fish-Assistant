"""Versioned conversation turns with a single event-loop submission boundary."""
import asyncio
from dataclasses import dataclass, field

from fat_fish.gateway.reply_schedule import DEFAULT_REPLY_WINDOW, ReplySchedule


class Superseded(asyncio.CancelledError):
    """A newer admitted input owns the response."""


@dataclass(eq=False)
class Input:
    key: tuple
    arrived: float
    message: object
    native: object
    parts: tuple
    work_file: str | None = None
    work_linked: bool = False
    resolved: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(eq=False)
class WorkFileHold:
    key: tuple
    reference: str | None
    arrived: float
    resolved: asyncio.Event = field(default_factory=asyncio.Event)


def _private_peer(message):
    return message.conversation.provider, message.conversation.bot, message.sender.subject


class Turn:
    def __init__(self, coordinator, item, principal, previous, reply_window):
        self.coordinator = coordinator
        self.key = item.key
        self.principal = principal
        self.native = item.native
        self.task = asyncio.current_task()
        self.superseded = False
        self.committed = False
        self.version = previous.version + 1 if previous else 1
        self.items = sorted([*previous.items, item] if previous else [item], key=lambda part: part.arrived)
        self.limit = self.items[0].arrived + coordinator.maximum
        self.schedule = previous.schedule if previous else ReplySchedule(item.arrived, window=reply_window)
        self.schedule.update(self.items[-1].arrived, latest=self.limit)

    def check(self):
        if self.superseded:
            raise Superseded()

    def pending(self):
        if asyncio.get_running_loop().time() >= self.limit:
            return ()
        pending = tuple(self.coordinator.pending.get(self.key, ()))
        if len(self.items) == 1 and self.items[0].work_file:
            return (*pending, *self.coordinator.work_holds_for(self.items[0]))
        return pending

    async def ready(self):
        self.check()
        while not self.committed and (pending := tuple(self.pending())):
            try:
                async with asyncio.timeout_at(self.limit):
                    await asyncio.gather(*(item.resolved.wait() for item in pending))
            except TimeoutError:
                break
            self.check()

    def commit(self):
        self.check()
        if not self.committed and self.pending():
            return False
        self.committed = True
        return True


class ChatTurns:
    def __init__(self, maximum=12):
        self.maximum = maximum
        self.active = {}
        self.pending = {}
        self.work_holds = {}

    def receive(self, message, native, arrived, *, work_file=None):
        key = message.conversation.storage_key, message.sender.storage_key
        item = Input(key, arrived, message, native, tuple(native.get_messages()), work_file=work_file)
        self.pending.setdefault(key, set()).add(item)
        return item

    def resolve(self, item):
        if item is None or item.resolved.is_set():
            return
        entries = self.pending[item.key]
        entries.remove(item)
        if not entries:
            self.pending.pop(item.key)
        item.resolved.set()

    def hold_work_file(self, provider, bot, peer, reference, arrived):
        key = provider, bot, peer
        hold = WorkFileHold(key, reference, arrived)
        self.work_holds.setdefault(key, set()).add(hold)
        return hold

    def resolve_work_file(self, hold):
        if hold is None or hold.resolved.is_set():
            return
        entries = self.work_holds.get(hold.key)
        if entries is not None:
            entries.discard(hold)
            if not entries:
                self.work_holds.pop(hold.key)
        hold.resolved.set()

    def work_holds_for(self, item):
        return tuple(hold for hold in self.work_holds.get(_private_peer(item.message), ())
                     if item.arrived <= hold.arrived
                     and hold.reference in {None, item.message.message_id})

    async def ready_work_source(self, hold, message):
        key = message.conversation.storage_key, message.sender.storage_key
        candidates = [item for item in self.pending.get(key, ())
                      if item.work_file and hold in self.work_holds_for(item)]
        if candidates:
            try:
                async with asyncio.timeout_at(hold.arrived + self.maximum):
                    await asyncio.gather(*(item.resolved.wait() for item in candidates))
            except TimeoutError:
                pass

    def link_work_file(self, hold, message, reference, principal):
        if hold is None or hold.resolved.is_set() or hold.reference not in {None, reference}:
            return False
        key = message.conversation.storage_key, message.sender.storage_key
        turn = self.active.get(key)

        def matches(item):
            return (item.work_file and item.message.message_id == reference
                    and hold in self.work_holds_for(item))

        if turn is not None:
            if (turn.committed or turn.superseded or turn.principal != principal
                    or len(turn.items) != 1 or not matches(turn.items[0])):
                return False
            turn.native.set_extra("agent_stop_requested", True)
            self._suppress(turn)
            return True
        for item in self.pending.get(key, ()):
            if matches(item):
                item.work_linked = True
                return True
        return False

    def admit(self, item, principal, *, reply_window=DEFAULT_REPLY_WINDOW):
        previous = self.active.get(item.key)
        if (previous and (previous.committed or previous.principal != principal
                          or asyncio.get_running_loop().time() >= previous.limit
                          or len(previous.items) >= 16
                          or sum(len(part.message.text) for part in previous.items) + len(item.message.text) > 8000)):
            previous = None
        turn = Turn(self, item, principal, previous, reply_window)
        self.active[item.key] = turn
        if previous:
            for path in tuple(getattr(previous.native, "_temporary_local_files", ())):
                item.native.track_temporary_local_file(path)
                previous.native.untrack_temporary_local_file(path)
            previous.superseded = True
            previous.native.set_extra("_ffa_reply_superseded", True)
            # The cancelled runner can remain registered while its read tool drains.
            previous.native.set_extra("agent_stop_requested", True)
            previous.native.stop_event()
            previous.task.cancel()
        self.resolve(item)
        return turn

    def retract(self, notice):
        key = notice.conversation.storage_key, notice.actor.storage_key
        turn = self.active.get(key)
        if turn is None or not any(item.message.event_id == notice.event_id for item in turn.items):
            return
        self._suppress(turn)

    @staticmethod
    def _suppress(turn):
        turn.superseded = True
        turn.native.set_extra("_ffa_reply_superseded", True)
        turn.native.stop_event()
        if turn.task is not asyncio.current_task():
            turn.task.cancel()

    def finish(self, turn):
        if self.active.get(turn.key) is turn:
            del self.active[turn.key]
