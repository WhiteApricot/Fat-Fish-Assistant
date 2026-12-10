"""Fixture coverage for pressure-gated scheduler leasing."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch

from fat_fish.tasks import scheduler as queue_scheduler
from fat_fish.tasks.executor import ReadExecutor, ReadSlice
from fat_fish.tasks.store import TaskStore


class QueuePressureTests(unittest.IsolatedAsyncioTestCase):
    def test_linux_samples_available_memory_and_queue_volume_only(self):
        volume = Path("isolated-volume")
        with patch.object(queue_scheduler.sys, "platform", "linux"), patch.object(
            Path, "open", mock_open(read_data="MemFree: 8192048 kB\nMemAvailable: 280000 kB\n"),
        ), patch.object(queue_scheduler, "disk_usage", return_value=SimpleNamespace(free=200_000_000)) as disk:
            self.assertEqual(queue_scheduler._linux_background_pressure(volume), ("memory", "disk"))
            disk.assert_called_once_with(volume)
        with patch.object(queue_scheduler.sys, "platform", "linux"), patch.object(
            Path, "open", side_effect=OSError(),
        ), patch.object(queue_scheduler, "disk_usage", return_value=SimpleNamespace(free=1_000_000_000)):
            self.assertEqual(queue_scheduler._linux_background_pressure(volume), ())
        with patch.object(queue_scheduler.sys, "platform", "win32"), patch.object(Path, "open") as stats:
            self.assertEqual(queue_scheduler._linux_background_pressure(volume), ())
            stats.assert_not_called()

    async def test_pressure_skips_aged_heavy_tasks_and_preserves_dispatch_recovery_expiry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stamp = [1]
        store = TaskStore(root / "queue.db", clock=lambda: stamp[0])
        heavy = store.submit("room", "heavy", {"exploration": {}}, priority=3, expires=1500)
        expired = store.submit("room", "expired", {"daily_summary": {}}, priority=3, expires=5)
        stamp[0] = 900
        front = store.submit("room", "front", {}, priority=1, expires=1500)
        requested = store.submit("room", "requested", {}, priority=2, expires=1500)
        delivery = store.submit("room", "recommendation", {"recommendation": {}}, priority=3, expires=1500)
        attempts = []

        async def handle(lease):
            attempts.append(lease.task_id)
            return ReadSlice({"ok": True})

        executor = ReadExecutor(store, handle)
        for _ in range(2):
            self.assertTrue(await executor.run_once(defer_background=True))
        self.assertEqual(attempts, [front, requested])
        with patch.object(executor, "_recover_expired", wraps=executor._recover_expired) as recovery:
            self.assertFalse(await executor.run_once(defer_background=True))
            recovery.assert_called_once()
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM external_read_task WHERE id=?", (heavy,)).fetchone()[0],
                             "queued")
            self.assertEqual(db.execute("SELECT state FROM external_read_task WHERE id=?", (expired,)).fetchone()[0],
                             "expired")
        self.assertTrue(await executor.run_once())
        self.assertTrue(await executor.run_once())
        self.assertEqual(attempts, [front, requested, heavy, delivery])

    async def test_scheduler_resumes_on_a_healthy_sample_without_resubmission(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = TaskStore(root / "queue.db")
        heavy = store.submit("room", "heavy", {"daily_summary": {}}, priority=3, expires=store.clock() + 20)
        front = store.submit("room", "front", {}, priority=2, expires=store.clock() + 20)
        pressed = [True]
        reached = asyncio.Event()
        drained = asyncio.Event()
        attempts = []

        async def handle(lease):
            attempts.append(lease.task_id)
            (reached if lease.task_id == front else drained).set()
            return ReadSlice({"ok": True})

        runner = queue_scheduler.ReadScheduler(ReadExecutor(store, handle), poll_interval=.01)
        sample = Mock(side_effect=lambda _: ("memory",) if pressed[0] else ())
        with patch.object(queue_scheduler, "_linux_background_pressure", sample), patch.object(
            queue_scheduler, "_PRESSURE_SAMPLE_INTERVAL", .02,
        ):
            runner.start()
            try:
                await asyncio.wait_for(reached.wait(), 2)
                self.assertEqual(attempts, [front])
                pressed[0] = False
                runner.notify()
                await asyncio.wait_for(drained.wait(), 2)
                self.assertEqual(attempts, [front, heavy])
            finally:
                await asyncio.wait_for(runner.close(), 2)
