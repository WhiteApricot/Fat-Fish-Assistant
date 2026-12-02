from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))

from fat_fish.communication.runtime import CommunicationRuntime


class ReplyOutboxTests(unittest.IsolatedAsyncioTestCase):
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
