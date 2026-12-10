"""Lifecycle for polling the durable external read queue."""

import asyncio
import logging
from pathlib import Path
from shutil import disk_usage
import sys
from time import monotonic

from fat_fish.tasks.executor import ReadExecutor

logger = logging.getLogger(__name__)

_READINESS_RETRY_DELAY = 2
PLAN_POLL_INTERVAL_SECONDS = 30
_PRESSURE_SAMPLE_INTERVAL = 3
_MEMORY_FLOOR_KIB = 384 * 1024
_DISK_FLOOR_BYTES = 256 * 1024 * 1024


def _linux_background_pressure(queue_volume):
    if sys.platform != "linux":
        return ()
    reasons = []
    try:
        with Path("/proc/meminfo").open(encoding="ascii") as stats:
            for line in stats:
                if line.startswith("MemAvailable:"):
                    _, available, unit = line.split()
                    if unit == "kB" and int(available) < _MEMORY_FLOOR_KIB:
                        reasons.append("memory")
                    break
    except (OSError, ValueError):
        pass
    try:
        if disk_usage(queue_volume).free < _DISK_FLOOR_BYTES:
            reasons.append("disk")
    except OSError:
        pass
    return tuple(reasons)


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
        startup = None
        registration_pending = self.executor.prepare_runtime is not None
        next_plan = 0.0
        next_pressure_check = 0.0
        pressure = ()
        while not self._stop.is_set():
            self._wake.clear()
            if registration_pending:
                startup = await self._register_readiness()
                registration_pending = startup is None
                if self._stop.is_set():
                    break
            if monotonic() >= next_plan:
                next_plan = monotonic() + PLAN_POLL_INTERVAL_SECONDS
                try:
                    if self.enqueue_due is not None:
                        await asyncio.to_thread(self.enqueue_due)
                    if self.maintenance is not None:
                        await asyncio.wait_for(self.maintenance(), timeout=3)
                except Exception as exc:
                    logger.warning("External queue maintenance unavailable (%s)", type(exc).__name__)
            if monotonic() >= next_pressure_check:
                next_pressure_check = monotonic() + _PRESSURE_SAMPLE_INTERVAL
                observed = await asyncio.to_thread(_linux_background_pressure, Path(self.executor.store.path).parent)
                if observed != pressure:
                    logger.info("External background leasing %s",
                                "deferred (" + ", ".join(observed) + ")" if observed else "resumed")
                pressure = observed
            if self._stop.is_set():
                break
            try:
                claimed = await self.executor.run_once(defer_background=bool(pressure))
            except Exception:
                logger.exception("External read scheduler could not settle a queue attempt")
            else:
                if claimed:
                    if startup is not None:
                        readiness = self.executor.startup_readiness
                        if readiness != "unknown":
                            if readiness == "degraded" and not self._stop.is_set():
                                await self._retry_readiness(startup)
                            startup = None
                    continue
            try:
                await asyncio.wait_for(self._wake.wait(), self.poll_interval)
            except TimeoutError:
                pass

    async def _register_readiness(self):
        try:
            generation = await asyncio.to_thread(self.executor.store.schedule_readiness)
            if (generation is None and not self._stop.is_set()
                    and await self.executor.recover_expired() and not self._stop.is_set()):
                # Register after the previous owner and OS guards have closed,
                # before a queued task can claim the newly available slot.
                generation = await asyncio.to_thread(self.executor.store.schedule_readiness)
            if generation is not None:
                self.executor.startup_readiness = "unknown"
            if self._stop.is_set():
                await asyncio.to_thread(self.executor.store.cancel_readiness)
            return generation
        except Exception as exc:
            logger.warning("DSH readiness scheduling unavailable (%s)", type(exc).__name__)
            return None

    async def _retry_readiness(self, startup):
        try:
            await asyncio.to_thread(self.executor.store.retry_readiness, startup, delay=_READINESS_RETRY_DELAY)
            if self._stop.is_set():
                await asyncio.to_thread(self.executor.store.cancel_readiness)
        except Exception as exc:
            logger.warning("DSH readiness retry unavailable (%s)", type(exc).__name__)
