"""Collect acknowledged native message sends within the current reply operation."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class NativeReceipts:
    transport: object
    owner: asyncio.Task
    delivered: list[str] = field(default_factory=list)
    uncertain: bool = False

    def record(self, message_id):
        if message_id is None:
            self.uncertain = True
        else:
            self.delivered.append(message_id)

    def accepted(self):
        return bool(self.delivered) and not self.uncertain


@contextmanager
def collect_receipts(slot: ContextVar, transport):
    existing = slot.get()
    owner = asyncio.current_task()
    if existing is not None and existing.transport is transport and existing.owner is owner:
        yield existing
        return
    receipts = NativeReceipts(transport, owner)
    token = slot.set(receipts)
    try:
        yield receipts
    finally:
        slot.reset(token)
