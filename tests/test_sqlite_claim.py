from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch
import unittest
from types import SimpleNamespace

from fat_fish.gateway.dedup import SeenMessages
from fat_fish.gateway.claim_checkpoint import ClaimLedgerBusy
from fat_fish.communication.runtime import CommunicationRuntime
from time import monotonic, sleep


class SQLiteClaimTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "delivery.sqlite3"
        self.ledger = SeenMessages(self.path)
        self.ledger.open()
        self.addCleanup(self.ledger.close)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires WAL-reset fix")
    def test_balanced_backpressure_and_reader_release(self):
        self.ledger.close()
        ledger = SeenMessages(self.path, durability="balanced")
        ledger.open()
        self.addCleanup(ledger.close)
        worker = ledger._checkpoint
        worker.soft = 24_000
        worker.hard = 200_000
        self.assertEqual(ledger._writer.execute("PRAGMA synchronous").fetchone(), (1,))
        self.assertEqual(ledger._writer.execute("PRAGMA wal_autocheckpoint").fetchone(), (0,))
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM delivery").fetchone()
            with self.assertRaises(ClaimLedgerBusy):
                for index in range(200):
                    self.assertTrue(ledger.begin_delivery("reply", str(index)))
            peak = worker.size()
            for _ in range(3):
                with self.assertRaises(ClaimLedgerBusy):
                    ledger.begin_delivery("reply", "blocked")
            self.assertEqual(worker.size(), peak)
        deadline = monotonic() + 30
        while True:
            try:
                self.assertTrue(ledger.begin_delivery("reply", "blocked"))
                break
            except ClaimLedgerBusy:
                if monotonic() >= deadline:
                    raise
                sleep(.1)
        while True:
            try:
                self.assertFalse(ledger.begin_delivery("reply", "blocked"))
                break
            except ClaimLedgerBusy:
                if monotonic() >= deadline:
                    raise
                sleep(.1)
        self.assertEqual(ledger._writer.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        ledger.close()
        self.assertFalse(worker.worker.is_alive())

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires WAL-reset fix")
    def test_balanced_concurrent_writer_and_checkpoint(self):
        self.ledger.close()
        ledger = SeenMessages(self.path, durability="balanced")
        ledger.open()
        self.addCleanup(ledger.close)
        worker = ledger._checkpoint
        worker.soft = 16_384
        with ThreadPoolExecutor(10) as pool:
            for wave in range(40):
                gate = Barrier(10)

                def claim(index):
                    gate.wait()
                    ident = str(index) if wave % 2 else "shared"
                    return ledger.begin_delivery("reply", f"{wave}:{ident}")

                self.assertEqual(sum(pool.map(claim, range(10))), 10 if wave % 2 else 1)
        deadline = monotonic() + 20
        while worker.last is None and monotonic() < deadline:
            sleep(.1)
        self.assertIsNotNone(worker.last)
        self.assertEqual(ledger._writer.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires WAL-reset fix")
    def test_balanced_retries_checkpoint_after_operational_error(self):
        self.ledger.close()
        ledger = SeenMessages(self.path, durability="balanced")
        ledger.open()
        self.addCleanup(ledger.close)
        worker = ledger._checkpoint
        real_checkpoint = worker.checkpoint
        failed = Event()

        def fail_once():
            if not failed.is_set():
                failed.set()
                raise sqlite3.OperationalError("injected checkpoint failure")
            return real_checkpoint()

        with patch.object(worker, "checkpoint", fail_once):
            self.assertTrue(ledger.begin_delivery("reply", "checkpoint-retry"))
            worker.wake.set()
            self.assertTrue(failed.wait(5))
            deadline = monotonic() + 20
            while worker.last is None and monotonic() < deadline:
                sleep(.1)
            self.assertIsNotNone(worker.last)
            self.assertEqual(worker.failures, 1)
        self.assertFalse(ledger.begin_delivery("reply", "checkpoint-retry"))

    def test_concurrent_claims_and_durable_reopen(self):
        with ThreadPoolExecutor(10) as pool:
            for same_id in (True, False):
                gate = Barrier(10)

                def claim(index):
                    gate.wait()
                    return self.ledger.begin_delivery("reply", "same" if same_id else str(index))

                self.assertEqual(sum(pool.map(claim, range(10))), 1 if same_id else 10)
        self.ledger.close()
        self.ledger.open()
        self.assertFalse(self.ledger.begin_delivery("reply", "same"))
        self.assertTrue(self.ledger.finish_delivery("reply", "same", "retryable"))
        self.assertTrue(self.ledger.begin_delivery("reply", "same"))
        self.assertTrue(self.ledger.finish_delivery("reply", "same", "submitted"))
        self.assertFalse(self.ledger.finish_delivery("reply", "same", "retryable"))

    def test_failed_transaction_rolls_back_and_writer_remains_usable(self):
        with self.assertRaises(sqlite3.OperationalError):
            with self.ledger._admission_transaction() as db:
                db.execute("INSERT INTO delivery VALUES ('partial', 'processing', 0)")
                db.execute("INSERT INTO missing VALUES (1)")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT id FROM delivery WHERE id='partial'").fetchone())
        self.assertTrue(self.ledger.begin_delivery("ingress", "after-error"))

    def test_child_process_claim_survives_immediate_exit(self):
        script = (
            "import os, sys\n"
            "from fat_fish.gateway.dedup import SeenMessages\n"
            "ledger = SeenMessages(sys.argv[1])\n"
            "ledger.open()\n"
            "os._exit(0 if ledger.begin_delivery('ingress', 'child') else 1)\n"
        )
        run([sys.executable, "-c", script, str(self.path)], check=True, timeout=30)
        self.assertFalse(self.ledger.begin_delivery("ingress", "child"))
        self.assertEqual(self.ledger.delivery("ingress", "child"), "processing")

    def test_child_exit_before_commit_releases_claim(self):
        script = (
            "import os, sys\n"
            "from fat_fish.gateway.dedup import SeenMessages\n"
            "ledger = SeenMessages(sys.argv[1])\n"
            "ledger.open()\n"
            "with ledger._admission_transaction() as db:\n"
            "    db.execute(\"INSERT INTO delivery VALUES (?, 'processing', 0)\",\n"
            "               (ledger._delivery_id('ingress', 'unfinished'),))\n"
            "    os._exit(0)\n"
        )
        run([sys.executable, "-c", script, str(self.path)], check=True, timeout=30)
        self.assertTrue(self.ledger.begin_delivery("ingress", "unfinished"))

    def test_competing_writer_cannot_publish_an_uncommitted_claim(self):
        with closing(sqlite3.connect(self.path)) as other, ThreadPoolExecutor(1) as pool:
            other.execute("BEGIN IMMEDIATE")
            entered = Event()

            def claim():
                entered.set()
                return self.ledger.begin_delivery("ingress", "contended")

            future = pool.submit(claim)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(future.done())
                self.assertIsNone(self.ledger.delivery("ingress", "contended"))
            finally:
                other.rollback()
            self.assertTrue(future.result(timeout=5))


class ClaimRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_ingress_retries_same_event_and_deduplicates_concurrent_arrival(self):
        import asyncio

        with TemporaryDirectory() as directory:
            runtime = CommunicationRuntime(None, Path(directory) / "claim.db")
            event = SimpleNamespace(event_id="original-onebot-id")
            admission = object()
            original = runtime.seen.begin_delivery
            blocked = Event()
            blocked.set()

            def claim(scope, ident):
                self.assertEqual((scope, ident), ("ingress", event.event_id))
                if blocked.is_set():
                    raise ClaimLedgerBusy("ingress pressure")
                return original(scope, ident)

            with (patch.object(runtime, "authorize", return_value=admission),
                  patch.object(runtime.seen, "begin_delivery", claim)):
                requests = [asyncio.create_task(runtime.admit_async(event)) for _ in range(2)]
                await asyncio.sleep(.1)
                self.assertTrue(all(not task.done() for task in requests))
                blocked.clear()
                results = await asyncio.wait_for(asyncio.gather(*requests), 3)
            self.assertEqual(sum(result is admission for result in results), 1)

    async def test_claim_and_settlement_retry_do_not_repeat_native_send(self):
        with TemporaryDirectory() as directory:
            runtime = CommunicationRuntime(None, Path(directory) / "claim.db")
            event = SimpleNamespace(
                event_id="message", conversation=SimpleNamespace(provider="qq", storage_key="peer"),
            )
            admission = SimpleNamespace(principal_id="principal")
            runtime.connections["qq"] = SimpleNamespace(state="healthy")
            begin, finish = runtime.seen.begin_delivery, runtime.seen.finish_delivery
            calls = {"claim": 0, "finish": 0, "send": 0}

            def claim(*args):
                calls["claim"] += 1
                if calls["claim"] == 1:
                    raise ClaimLedgerBusy("claim pressure")
                return begin(*args)

            def settle(*args, **kwargs):
                calls["finish"] += 1
                if calls["finish"] == 1:
                    raise ClaimLedgerBusy("settlement pressure")
                return finish(*args, **kwargs)

            async def send(_):
                calls["send"] += 1
                return {"data": {"message_id": 1729}}

            with (patch.object(runtime, "authorize", return_value=admission),
                  patch.object(runtime.seen, "begin_delivery", claim),
                  patch.object(runtime.seen, "finish_delivery", settle)):
                await runtime.reply(event, admission, 1, send)
                await runtime.reply(event, admission, 1, send)
            self.assertEqual(calls, {"claim": 3, "finish": 2, "send": 1})
            self.assertEqual(runtime.seen.delivery("reply:peer", "message:1"), "submitted")
            with closing(sqlite3.connect(runtime.seen.path)) as db:
                self.assertEqual(db.execute("SELECT message_id FROM delivery_receipt").fetchone(),
                                 ("1729",))
