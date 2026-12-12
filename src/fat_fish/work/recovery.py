"""Reconnect by querying the original task. Never repeat the operation."""
import asyncio
from uuid import uuid4

from .protocol import STATES


class Reconciliation:
    def __init__(self, service):
        self.service = service
        self.pending = {}
        self.runner = None

    def schedule(self, link):
        if not self.pending or self.runner is link:
            return
        self.runner = link
        self.service._schedule(self._run(link))

    async def _run(self, link):
        try:
            while self.pending and self.service.transport.link is link:
                await self.retry(link)
        finally:
            if self.runner is link:
                self.runner = None

    async def query(self, link, row):
        task = row["id"]
        options = {}
        if "task.query.result" in getattr(link, "capabilities", ()):
            options = {"report_position": True, "message_id": str(uuid4())}
        if options or row["state"] == "pending_submit":
            self.pending[task] = (link, options.get("message_id"), row)
        await link.send("task.query", task_id=task, after_seq=row["seq"], **options)

    async def answer(self, link, packet):
        task = packet["task_id"]
        entry = self.pending.get(task)
        if not entry or entry[0] is not link or not entry[1] or entry[1] != packet.get("reply_to"):
            return
        if packet.get("found") is not True:
            return  # Recheck before declaring an unknown outcome.
        seq = packet.get("seq")
        if type(seq) is not int or seq < 0 or packet.get("state") not in STATES:
            raise ValueError("Invalid query position")
        current = await asyncio.to_thread(self.service.store.get, task)
        if current["seq"] != seq:
            return  # Replay must be committed before we settle the query.
        if self.pending.get(task) is not entry or self.service.transport.link is not link:
            return
        self.pending.pop(task, None)
        if seq == 0:
            await asyncio.to_thread(self.service.store.receipt, task, link.worker_id, True)
        elif current["state"] == "outcome_unknown" and current["code"] == "outcome_unknown":
            await asyncio.to_thread(self.service.store.restore_position, current)
        if current["action"] == "file.put" and packet["state"] in {"queued", "running"}:
            await self.service.resume_upload(link, current)

    async def retry(self, link, delay=10):
        batch = set(self.pending)
        for attempt in range(3):
            await asyncio.sleep(delay)
            if self.service.transport.link is not link:
                return
            for task, (owner, _, original) in list(self.pending.items()):
                if task not in batch or owner is not link:
                    continue
                row = await asyncio.to_thread(self.service.store.get, task)
                if task not in self.pending or self.service.transport.link is not link:
                    continue
                if row["seq"] != original["seq"] or row["state"] != original["state"]:
                    self.pending.pop(task, None)
                elif attempt < 2:
                    await self.query(link, row)
                else:
                    self.pending.pop(task, None)
                    if await asyncio.to_thread(self.service.store.unresolved, row):
                        self.service.notify(task)
            if not batch.intersection(self.pending):
                break
