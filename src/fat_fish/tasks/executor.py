"""Run one bounded, cancellable read slice against a persistent lease."""

import asyncio
from dataclasses import dataclass
import logging
from time import monotonic
from typing import Awaitable, Callable

from fat_fish.external_platform.process_fence import prior_stopped, track_processes, worker_identity
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.tasks.store import Lease, TaskStore


@dataclass(frozen=True)
class ReadSlice:
    document: dict
    resume_after: float | None = None
    failed: bool = False
    screenshot: bytes | None = None


_READINESS_BUDGET = 75
logger = logging.getLogger(__name__)


def _account_reply_stage(checkpoint):
    if "notices" not in checkpoint:
        return "notification_read"
    if "reply_proof" not in checkpoint:
        return "notification_verify"
    if (checkpoint["reply_proof"].get("candidate", {}).get("trigger") == "verified_mention"
            and "mention_intent" not in checkpoint):
        return "mention_classification"
    if "reply_context" not in checkpoint:
        return "public_evidence"
    if "reply_text" not in checkpoint:
        return "reply_draft"
    return "reply_dispatch"


class ReadExecutor:
    """Handlers must wait for their I/O or subprocess tree to stop before returning."""

    def __init__(self, store: TaskStore, handler: Callable[[Lease], Awaitable[ReadSlice]],
                 *, timeout: float = 20, prepare_runtime=None, readiness_timeout=_READINESS_BUDGET,
                 wsl_timing=None, needs_dsh=None, media_budget=None):
        if not 0 < timeout < 300 or not 0 < readiness_timeout < 180:
            raise ValueError("External read timeout must be bounded")
        self.store = store
        self.handler = handler
        self.timeout = timeout
        self.prepare_runtime = prepare_runtime if callable(prepare_runtime) else None
        self.readiness_timeout = readiness_timeout
        self.wsl_timing = wsl_timing
        self.needs_dsh = needs_dsh
        self.media_budget = media_budget
        if wsl_timing is not None and not callable(needs_dsh):
            raise ValueError("Windows DSH requires a trusted slice selector")
        self.worker = worker_identity()
        self.startup_readiness = "unknown" if self.prepare_runtime else "disabled"
        self.startup_readiness_reason = "waiting_for_handshake" if self.prepare_runtime else "runtime_not_configured"

    async def run_once(self, *, defer_background=False) -> bool:
        # The task owns its lease through settlement even if the caller shuts down.
        attempt = asyncio.create_task(self._run_once(defer_background=defer_background))
        try:
            return await asyncio.shield(attempt)
        except asyncio.CancelledError:
            await attempt
            raise

    async def recover_expired(self):
        """Try the normal OS-supervised settlement without claiming a new task."""
        return await asyncio.to_thread(self._recover_expired)

    async def _run_once(self, *, defer_background=False):
        options = {"worker": self.worker, "defer_background": defer_background}
        if self.prepare_runtime is not None:
            reserve = self.wsl_timing.cleanup_reserve if self.wsl_timing is not None else 5
            options["readiness_seconds"] = self.readiness_timeout + reserve
        if self.wsl_timing is not None or self.media_budget is not None:
            options["select_lease_seconds"] = self._lease_seconds
        lease = await asyncio.to_thread(self.store.claim, self.timeout + 5, **options)
        if lease is None:
            if not await self.recover_expired():
                return False
            lease = await asyncio.to_thread(self.store.claim, self.timeout + 5, **options)
            if lease is None:
                return False
        budget = self.readiness_timeout if lease.runtime_readiness else self._slice_seconds(
            lease.payload, lease.checkpoint)
        remaining = min(budget, lease.deadline - self.store.clock())
        try:
            if remaining <= 0:
                raise TimeoutError
            with track_processes(lambda kind, address: self.store.record_guard(lease, kind, address)):
                result = await self._run_slice(lease, remaining)
            delay = result.resume_after
            state = "failed" if result.failed else ("succeeded" if delay is None else "queued")
            attachment = {} if result.screenshot is None else {"screenshot": result.screenshot}
            finished = await asyncio.to_thread(
                self.store.finish, lease, state=state,
                document=result.document, delay=0 if delay is None else delay, **attachment,
            )
        except ProcessCleanupUnconfirmed:
            # Keep the durable lease fenced until the supervisor proves teardown.
            raise
        except Exception as error:
            reason = "timeout" if isinstance(error, TimeoutError) else "read_failed"
            document = {"reason": reason}
            if not isinstance(error, _ReadCancelled):
                error_type = type(error).__name__
                if lease.runtime_readiness:
                    self.startup_readiness = "degraded"
                    self.startup_readiness_reason = "handshake_timeout" if reason == "timeout" else "handshake_failed"
                    logger.warning("FFA DSH SDK readiness unavailable (%s)", error_type)
                elif "exploration" in lease.payload:
                    stage = next(iter(lease.checkpoint or {}), "start")
                    logger.warning("FFA exploration failed (stage=%s, type=%s)", stage, error_type)
                elif "account_reply" in lease.payload:
                    stage = _account_reply_stage(lease.checkpoint or {})
                    document.update(stage=stage, error_type=error_type)
                    logger.warning("FFA Bilibili account reply failed (stage=%s, type=%s)", stage, error_type)
            finished = await asyncio.to_thread(self.store.finish, lease, state="failed", document=document)
        if not finished:
            await asyncio.to_thread(self.store.recover, lease)
        return True

    def _slice_seconds(self, payload, checkpoint):
        return self._budgets(payload, checkpoint)[0]

    def _lease_seconds(self, payload, checkpoint):
        return self._budgets(payload, checkpoint)[1]

    def _budgets(self, payload, checkpoint):
        if self.media_budget is not None and (budget := self.media_budget(payload, checkpoint)) is not None:
            return budget
        if self.wsl_timing is not None and self.needs_dsh(payload, checkpoint):
            return self.wsl_timing.slice, self.wsl_timing.slice + self.wsl_timing.cleanup_reserve
        return self.timeout, self.timeout + 5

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

    async def _warm_runtime(self, timeout):
        started = monotonic()
        ready = await self.prepare_runtime(timeout)
        status = "ready" if ready else "unavailable"
        self.startup_readiness = "ready" if ready else "degraded"
        self.startup_readiness_reason = "handshake_verified" if ready else "handshake_failed"
        logger.info("FFA DSH SDK readiness %s (elapsed=%.3fs)", status, monotonic() - started)
        return ReadSlice({"status": status}, failed=not ready)

    async def _run_slice(self, lease, timeout):
        operation = self._warm_runtime(timeout) if lease.runtime_readiness else self.handler(lease)
        handler = asyncio.create_task(asyncio.wait_for(operation, timeout))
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
