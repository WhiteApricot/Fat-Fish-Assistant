"""Run one bounded, cancellable read slice against a persistent lease."""

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable

from fat_fish.external_platform.process_fence import prior_stopped, track_processes, worker_identity
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.tasks.store import Lease, TaskStore


@dataclass(frozen=True)
class ReadSlice:
    document: dict
    resume_after: float | None = None
    failed: bool = False


class ReadExecutor:
    """Handlers must wait for their I/O or subprocess tree to stop before returning."""

    def __init__(self, store: TaskStore, handler: Callable[[Lease], Awaitable[ReadSlice]],
                 *, timeout: float = 20):
        if not 0 < timeout < 300:
            raise ValueError("External read timeout must be bounded")
        self.store = store
        self.handler = handler
        self.timeout = timeout
        self.worker = worker_identity()

    async def run_once(self) -> bool:
        # The task owns its lease through settlement even if the caller shuts down.
        attempt = asyncio.create_task(self._run_once())
        try:
            return await asyncio.shield(attempt)
        except asyncio.CancelledError:
            await attempt
            raise

    async def _run_once(self):
        lease = await asyncio.to_thread(self.store.claim, self.timeout + 5, worker=self.worker)
        if lease is None:
            if not await asyncio.to_thread(self._recover_expired):
                return False
            lease = await asyncio.to_thread(self.store.claim, self.timeout + 5, worker=self.worker)
            if lease is None:
                return False
        remaining = min(self.timeout, lease.deadline - self.store.clock())
        try:
            if remaining <= 0:
                raise TimeoutError
            with track_processes(lambda kind, address: self.store.record_guard(lease, kind, address)):
                result = await self._run_slice(lease, remaining)
            delay = result.resume_after
            state = "failed" if result.failed else ("succeeded" if delay is None else "queued")
            finished = await asyncio.to_thread(
                self.store.finish, lease, state=state,
                document=result.document, delay=0 if delay is None else delay,
            )
        except ProcessCleanupUnconfirmed:
            # Keep the durable lease fenced until the supervisor proves teardown.
            raise
        except Exception as error:
            reason = "timeout" if isinstance(error, TimeoutError) else "read_failed"
            finished = await asyncio.to_thread(self.store.finish, lease, state="failed",
                                               document={"reason": reason})
        if not finished:
            await asyncio.to_thread(self.store.recover, lease)
        return True

    def _recover_expired(self):
        if self.worker is None:
            return False
        execution = self.store.expired_execution()
        if execution is None:
            return False
        lease, previous, guards = execution
        try:
            stopped = prior_stopped(previous, guards, self.worker)
        except (OSError, ValueError):
            return False
        return stopped and self.store.recover(lease)

    async def _run_slice(self, lease, timeout):
        handler = asyncio.create_task(asyncio.wait_for(self.handler(lease), timeout))
        try:
            while True:
                done, _ = await asyncio.wait({handler}, timeout=0.25)
                if done:
                    return handler.result()
                if await asyncio.to_thread(self.store.cancellation_requested, lease):
                    raise _ReadCancelled
        finally:
            if not handler.done():
                handler.cancel()
            result, = await asyncio.gather(handler, return_exceptions=True)
            if isinstance(result, ProcessCleanupUnconfirmed):
                raise result


class _ReadCancelled(Exception):
    """The durable task was cancelled by its authorized caller."""
