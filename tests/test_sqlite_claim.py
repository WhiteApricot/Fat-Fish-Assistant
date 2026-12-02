from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from fat_fish.gateway.dedup import SeenMessages


class SQLiteClaimTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "delivery.sqlite3"
        self.ledger = SeenMessages(self.path)
        self.ledger.open()
        self.addCleanup(self.ledger.close)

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
