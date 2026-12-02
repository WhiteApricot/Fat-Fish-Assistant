import asyncio
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))

from fat_fish.communication.runtime import CommunicationRuntime
from fat_fish.gateway.claim_checkpoint import ClaimLedgerBusy


class ReplyOutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_observed_legacy_reply_is_settled_without_sending(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = CommunicationRuntime(None, Path(directory) / "claims.sqlite")
            event = SimpleNamespace(event_id="prior", conversation=SimpleNamespace(provider="qq", storage_key="peer"))
            runtime.connections["qq"] = SimpleNamespace(state="healthy")
            self.assertTrue(runtime.seen.begin_delivery("reply:peer", "prior:1"))

            async def send(_):
                self.fail("A legacy reply without a receipt must not be resent")

            self.assertIsNone(await runtime.reply(event, None, 1, send, persistent=True))
            self.assertEqual(runtime.seen.delivery("reply:peer", "prior:1"), "uncertain")

    async def test_duplicate_native_reply_cannot_reconcile_a_live_send(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = CommunicationRuntime(None, Path(directory) / "claims.sqlite")
            event = SimpleNamespace(event_id="live", conversation=SimpleNamespace(provider="qq", storage_key="peer"))
            admission = SimpleNamespace(principal_id="principal")
            runtime.connections["qq"] = SimpleNamespace(state="healthy")
            entered = asyncio.Event()
            release = asyncio.Event()
            result = {"message_id": 9000}

            async def send(_):
                entered.set()
                await release.wait()
                return result

            with patch.object(runtime, "authorize", return_value=admission):
                sending = asyncio.create_task(runtime.reply(event, admission, 1, send, persistent=True))
                try:
                    await asyncio.wait_for(entered.wait(), 60)
                    self.assertIsNone(await runtime.reply(event, admission, 1, send, persistent=True))
                    self.assertEqual(runtime.seen.delivery("reply:peer", "live:1"), "processing")
                finally:
                    release.set()
                    self.assertEqual(await sending, result)
            self.assertEqual(runtime.seen.delivery("reply:peer", "live:1"), "submitted")

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires WAL-reset fix")
    async def test_concurrent_receipts_survive_exhausted_settlement_reserve(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            with patch.dict(os.environ, {"FFA_CLAIM_DURABILITY": "balanced"}):
                runtime = CommunicationRuntime(None, Path(directory) / "claims.sqlite")
            runtime._settlement_slots = asyncio.Semaphore(2)
            ledger = runtime.seen
            ledger.open()
            cleanup.callback(ledger.close)
            worker = ledger._checkpoint
            worker.soft = 24_000
            worker.hard = 200_000
            admission = SimpleNamespace(principal_id="principal")
            runtime.connections["qq"] = SimpleNamespace(state="healthy")
            sends = []
            released = asyncio.Event()
            entered = asyncio.Event()

            async def send(index):
                sends.append(index)
                if len(sends) == 4:
                    entered.set()
                await released.wait()
                return {"message_id": 9000 + index}

            def pressure(byte_count):
                with closing(sqlite3.connect(ledger.path)) as writer, writer:
                    writer.execute("PRAGMA wal_autocheckpoint=0")
                    writer.execute("CREATE TABLE IF NOT EXISTS pressure(body BLOB)")
                    writer.execute("INSERT INTO pressure VALUES (zeroblob(?))", (byte_count,))

            with patch.object(runtime, "authorize", return_value=admission):
                replies = []
                ready = asyncio.create_task(entered.wait())
                try:
                    for index in range(4):
                        event = SimpleNamespace(event_id=str(index),
                                                conversation=SimpleNamespace(provider="qq", storage_key="peer"))
                        replies.append(asyncio.create_task(runtime.reply(
                            event, admission, 1, lambda _, index=index: send(index), persistent=True,
                        )))
                    done, _ = await asyncio.wait([ready, *replies], timeout=120,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    for reply in done.difference({ready}):
                        reply.result()
                    self.assertIn(ready, done, "Some replies did not reach transport")
                    with closing(sqlite3.connect(ledger.path)) as reader:
                        reader.execute("BEGIN")
                        reader.execute("SELECT count(*) FROM delivery").fetchone()
                        await asyncio.to_thread(pressure, worker.hard)
                        worker.wake.set()

                        async def checkpoint_blocked():
                            while worker.last is None or worker.last[0][1] <= worker.last[0][2]:
                                await asyncio.sleep(.05)

                        await asyncio.wait_for(checkpoint_blocked(), 120)
                        with self.assertRaises(ClaimLedgerBusy):
                            await asyncio.to_thread(ledger.begin_delivery, "ingress", "blocked")
                        self.assertTrue(await asyncio.to_thread(ledger.finish_delivery,
                                                               "reply:peer", "0:1", "processing"))
                        await asyncio.to_thread(pressure, 2**20)
                        self.assertGreaterEqual(worker.size(), worker.hard + 2**20)
                        released.set()

                        async def all_receipts_saved():
                            while True:
                                pending = await asyncio.to_thread(runtime.reply_outbox.pending)
                                if len(pending) == 4 and all(row[3] for row in pending):
                                    return
                                await asyncio.sleep(.05)

                        await asyncio.wait_for(all_receipts_saved(), 120)
                        self.assertFalse(any(reply.done() for reply in replies))
                        self.assertEqual(await asyncio.to_thread(ledger.delivery, "reply:peer", "0:1"), "processing")
                    await asyncio.wait_for(asyncio.gather(*replies), 120)
                finally:
                    for reply in [ready, *replies]:
                        if not reply.done():
                            reply.cancel()
                    await asyncio.gather(ready, *replies, return_exceptions=True)
            self.assertCountEqual(sends, range(4))
            self.assertEqual(runtime.reply_outbox.pending(), [])
            with closing(sqlite3.connect(ledger.path)) as db:
                self.assertCountEqual(db.execute("SELECT message_id FROM delivery_receipt").fetchall(),
                                      [(str(9000 + index),) for index in range(4)])

    async def test_restart_settles_receipt_and_unconfirmed_send(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "claims.sqlite"
            env = dict(os.environ, PYTHONPATH=str(SOURCE), FFA_CLAIM_DURABILITY="strict")
            subprocess.run(
                [sys.executable, "-B", "-c", """
import os
import sys
from fat_fish.communication.runtime import CommunicationRuntime

runtime = CommunicationRuntime(None, sys.argv[1])
runtime.seen.open()
scope = "reply:qq"
for operation in ("with-receipt", "without-receipt"):
    assert runtime.seen.begin_delivery(scope, operation)
    assert runtime.reply_outbox.reserve(scope, operation)
runtime.reply_outbox.record(scope, "with-receipt", "submitted", "12345")
os._exit(0)
""", str(ledger)], env=env, check=True, timeout=30,
            )
            runtime = CommunicationRuntime(None, ledger)
            runtime.seen.open()
            try:
                await runtime.recover_replies()
                for operation, state in (("with-receipt", "submitted"), ("without-receipt", "uncertain")):
                    self.assertEqual(runtime.seen.delivery("reply:qq", operation), state)
                    self.assertFalse(runtime.seen.begin_delivery("reply:qq", operation))
                with closing(sqlite3.connect(ledger)) as db:
                    self.assertEqual(db.execute("SELECT message_id FROM delivery_receipt").fetchall(), [("12345",)])
                self.assertEqual(runtime.reply_outbox.pending(), [])
                await runtime.recover_replies()
            finally:
                runtime.seen.close()

    async def test_pending_replies_have_capacity_and_unique_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = CommunicationRuntime(None, Path(directory) / "claims.sqlite")
            outbox = runtime.reply_outbox
            outbox.capacity = 1
            self.assertTrue(outbox.reserve("reply:qq", "first"))
            self.assertFalse(outbox.reserve("reply:qq", "first"))
            with self.assertLogs("fat_fish.communication.reply_outbox", level="WARNING"):
                self.assertFalse(outbox.reserve("reply:qq", "second"))
            outbox.remove("reply:qq", "first")
            self.assertTrue(outbox.reserve("reply:qq", "second"))
