"""Lifecycle for polling the durable external read queue."""

import asyncio
import logging
from time import monotonic

from fat_fish.tasks.executor import ReadExecutor

logger = logging.getLogger(__name__)


class ReadScheduler:
    def __init__(self, executor: ReadExecutor, *, poll_interval: float = 1, enqueue_due=None, maintenance=None):
        if not 0 < poll_interval <= 60:
            raise ValueError("External read poll interval must be bounded")
        self.executor = executor
        self.poll_interval = poll_interval
        self.enqueue_due = enqueue_due
        self.maintenance = maintenance
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._runner: asyncio.Task | None = None

    def start(self):
        if self._runner is not None and not self._runner.done():
            return
        self._stop.clear()
        self._runner = asyncio.create_task(self._run())

    def notify(self):
        self._wake.set()

    async def close(self):
        self._stop.set()
        self._wake.set()
        if self.executor.prepare_runtime is not None:
            try:
                await asyncio.to_thread(self.executor.store.cancel_readiness)
            except Exception as exc:
                logger.warning("DSH readiness cancellation unavailable (%s)", type(exc).__name__)
        runner = self._runner
        if runner is not None:
            await asyncio.shield(runner)

    async def _run(self):
        if self.executor.prepare_runtime is not None and not self._stop.is_set():
            try:
                await asyncio.to_thread(self.executor.store.schedule_readiness)
                if self._stop.is_set():
                    await asyncio.to_thread(self.executor.store.cancel_readiness)
            except Exception as exc:
                logger.warning("DSH readiness scheduling unavailable (%s)", type(exc).__name__)
        next_plan = 0.0
        while not self._stop.is_set():
            self._wake.clear()
            if monotonic() >= next_plan:
                next_plan = monotonic() + 30
                try:
                    if self.enqueue_due is not None:
                        await asyncio.to_thread(self.enqueue_due)
                    if self.maintenance is not None:
                        await asyncio.wait_for(self.maintenance(), timeout=3)
                except Exception as exc:
                    logger.warning("External queue maintenance unavailable (%s)", type(exc).__name__)
            try:
                claimed = await self.executor.run_once()
            except Exception:
                logger.exception("External read scheduler could not settle a queue attempt")
            else:
                if claimed:
                    continue
            try:
                await asyncio.wait_for(self._wake.wait(), self.poll_interval)
            except TimeoutError:
                pass
