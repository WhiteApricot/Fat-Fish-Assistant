"""Operator-approved remote Work pairing without copying device credentials."""
import hashlib
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import uuid4

from fat_fish_management.setup_work import accept_device
from fat_fish.work.service import WorkService


class RemotePairTests(unittest.TestCase):
    def test_approval_replay_expiry_and_rotation(self):
        with TemporaryDirectory() as directory:
            host = Path(directory)
            private = host / "private"
            private.mkdir()
            body = {"version": 1, "request_id": str(uuid4()), "expires": int(time.time()) + 500,
                    "token_sha256": hashlib.sha256(secrets.token_bytes(32)).hexdigest()}
            for invalid in (dict(body, expires=1), dict(body, extra="unapproved"), dict(body, token_sha256="bad")):
                with self.assertRaises(ValueError):
                    accept_device(host, invalid, "demo", 12345)
            self.assertFalse((private / "ffa-work.json").exists())
            reply = accept_device(host, body, "demo", 12345)
            self.assertEqual(set(reply), set(body) | {"certificate", "worker_id", "port"})
            self.assertNotIn("PRIVATE", reply["certificate"])
            self.assertIn("CERTIFICATE", reply["certificate"])
            for rotate in (False, True):
                with self.assertRaises(ValueError):
                    accept_device(host, body, "demo", 12345, rotate=rotate)
            updated = dict(body, token_sha256=secrets.token_hex(32), request_id=str(uuid4()))
            again = accept_device(host, updated, "other", 54321, rotate=True)
            self.assertEqual((again["worker_id"], again["port"]), ("demo", 12345))
            self.assertEqual(again["certificate"], reply["certificate"])
            service = WorkService.configured(private)
            self.assertEqual(service.current_credential(), updated["token_sha256"])
