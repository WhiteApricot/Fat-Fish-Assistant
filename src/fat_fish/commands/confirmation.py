"""Scope-bound, single-use confirmation previews."""
import secrets
import time


class PendingActions:
    """Synchronous operations run on the gateway event loop.

    An updated preview supersedes its own operation. Unrelated previews stay
    addressable by id. Never fall back to an older bare confirmation.
    """
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = {}
        self._ambiguous = set()

    def _active(self, key):
        entries = self.pending.get(key, {})
        now = self.clock()
        for ident, item in list(entries.items()):
            if now >= item[3]:
                del entries[ident]
        if not entries:
            self.pending.pop(key, None)
            self._ambiguous.discard(key)
        return entries

    def issue(self, actor, scope, operation, arguments):
        key = actor, scope
        if len(self.pending) >= 512:
            for candidate in list(self.pending):
                self._active(candidate)
        entries = self._active(key)
        def family(name):
            return "bili" if name.startswith("bili-") else name.removesuffix("-preparing")
        for ident, item in list(entries.items()):
            if family(item[1]) == family(operation):
                del entries[ident]
        if not entries:
            self._ambiguous.discard(key)
        else:
            self._ambiguous.add(key)
        ident = secrets.token_hex(5)
        entries[ident] = (scope, operation, tuple(arguments), self.clock() + 90)
        self.pending[key] = entries
        return ident

    def stage(self, event, actor, scope, operation, arguments):
        event.set_extra("_ffa_arm_preview", self.prepare(actor, scope, operation, arguments))

    def prepare(self, actor, scope, operation, arguments):
        """Invalidate superseded previews now, arm only after delivery."""
        ident = self.issue(actor, scope, operation + "-preparing", arguments)

        def delivered():
            item = self.peek(actor, scope, ident)
            if item is not None and item[1] == operation + "-preparing":
                self.pending[actor, scope][ident] = scope, operation, item[2], self.clock() + 90

        return delivered

    @staticmethod
    def delivered(event):
        if hasattr(event, "get_extra") and (callback := event.get_extra("_ffa_arm_preview")):
            event.set_extra("_ffa_arm_preview", None)
            callback()

    def choices(self, actor, scope):
        key = actor, scope
        entries = self._active(key)
        return {ident: item[1] for ident, item in entries.items()} if key in self._ambiguous else {}

    def peek(self, actor, scope, ident=None):
        entries = self._active((actor, scope))
        return entries.get(ident) if ident else next(reversed(entries.values()), None)

    def consume_latest(self, actor, scope, ident=None):
        key = actor, scope
        entries = self._active(key)
        if not entries:
            return None
        item = entries.pop(ident or next(reversed(entries)), None)
        if not entries:
            self.pending.pop(key, None)
            self._ambiguous.discard(key)
        return (item[1], item[2]) if item else None
