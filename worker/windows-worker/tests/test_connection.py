"""Connection data is bounded, device-only, and carries no bearer or user paths."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_worker import connection


class ConnectionTests(unittest.TestCase):
    def test_local_and_tunnel_endpoints_do_not_replace_identity(self):
        original = "wss://127.0.0.1:12345/work/v1/connect"
        config = dict(url=original, worker_id="test", certificate="pinned")
        self.assertEqual(connection.endpoint(config)["url"], original)
        for mode in ("ssh", "forward"):
            prefs = connection.preferences(mode, "trusted-server", 43210)
            pair = dict(config, connection=prefs)
            forwarded = connection.endpoint(pair)
            self.assertEqual(forwarded["url"], original.replace("12345", "43210"))
            self.assertEqual(pair["url"], original)
            self.assertEqual(forwarded["certificate"], config["certificate"])
            with patch.dict(os.environ, SystemRoot="Windows"):
                args = connection.ssh_args(pair)
                if mode == "ssh":
                    self.assertEqual(args[-2:], ["127.0.0.1:43210:127.0.0.1:12345", "trusted-server"])
                    self.assertIn("-oStrictHostKeyChecking=yes", args)
                else:
                    self.assertIsNone(args)
            for url in ("ws://127.0.0.1:12345/work/v1/connect", "wss://example.org:12345/work/v1/connect"):
                with self.assertRaises(ValueError):
                    connection.endpoint(dict(pair, url=url))

    def test_alias_validation_and_request_redaction(self):
        for name, port in [("-v", 2048), ("x y", 2048), ("x\n", 2048), ("user@host", 2048),
                           ("name", True), ("name", 443), ("name", 65536)]:
            with self.assertRaises(ValueError):
                connection.preferences("ssh", name, port)
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "profile.json"
            request = Path(folder) / "request.json"
            tokens = []
            connection.request(cfg, request, encrypt=lambda token: tokens.append(token) or b"protected")
            data = json.loads(request.read_bytes())
            self.assertEqual(set(data), {"version", "expires", "request_id", "token_sha256"})
            self.assertEqual(data["token_sha256"], hashlib.sha256(tokens[0]).hexdigest())
            self.assertNotIn(tokens[0], request.read_bytes())
            self.assertEqual(next(cfg.parent.glob("*.dpapi")).read_bytes(), b"protected")
            data.update(certificate="invalid", worker_id="work", port=2049)
            request.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                connection.complete(cfg, request, decrypt=lambda _: b"mismatch")
            self.assertFalse(cfg.exists())

class IndependentProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_structured_request_and_reply_without_importing_chat_or_core(self):
        from datetime import datetime, timedelta, timezone
        from uuid import uuid4
        import asyncio
        from types import SimpleNamespace
        import aiohttp
        from fat_fish_worker.client import Client
        from fat_fish_worker.runtime import Runtime

        with tempfile.TemporaryDirectory() as folder:
            runtime = Runtime({"worker_id": "demo"}, Path(folder))
            queue, received = asyncio.Queue(), asyncio.Queue()
            connection_id = str(uuid4())

            def frame(kind, **data):
                payload = dict(version=1, connection_id=connection_id, message_id=str(uuid4()), type=kind, **data)
                return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(payload))

            class Peer:
                async def send_str(self, data):
                    await received.put(json.loads(data))

                async def receive(self):
                    return frame("hello.ok", worker_id="demo")

                async def __aiter__(self):
                    while (packet := await queue.get()) is not None:
                        yield packet

            job = asyncio.create_task(Client(runtime, "synthetic").connected(Peer()))
            try:
                async with asyncio.timeout(12):
                    self.assertEqual((await received.get())["type"], "hello")
                    task_id = str(uuid4())
                    await queue.put(frame("task.submit", task_id=task_id, action="device.status", params={},
                        authorization=dict(role="owner", grant_id="demo", policy_revision=0, lease_seconds=60),
                        limits=dict(timeout_seconds=6, output_bytes=4096),
                        submit_by=(datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()))
                    self.assertEqual((await received.get())["type"], "task.accepted")
                    while True:
                        result = await received.get()
                        self.assertEqual(result["task_id"], task_id)
                        if result.get("state") not in ("running", "queued"):
                            break
                    self.assertEqual(result["state"], "succeeded")
                    self.assertIn("free_bytes", result["result"])
            finally:
                await queue.put(None)
                await job
                await runtime.close()
