"""Work TLS bootstrap and protocol round trip without a live messaging platform."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import ssl
import tempfile
import unittest

from aiohttp import ClientSession, WSServerHandshakeError

from fat_fish_management.setup_work import provision
from fat_fish.work.protocol import frame
from fat_fish.work.security import Requester
from fat_fish.work.service import Origin, WorkService


class WorkLoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_connection_authorization_and_persisted_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host, worker = root / "ffa", root / "worker"
            private = host / "private"
            private.mkdir(parents=True)
            sealed = []

            def protect(value):
                sealed.append(value)
                return b"test-credential-wrapped"

            worker_path = provision(host, worker, "smoke-worker", 18741, protect=protect)
            settings = json.loads((private / "ffa-work.json").read_text(encoding="utf-8"))
            worker_settings = json.loads(worker_path.read_text(encoding="utf-8"))
            self.assertEqual(settings["token_sha256"], sha256(sealed[0]).hexdigest())
            self.assertNotIn(sealed[0].decode(), worker_path.read_text(encoding="utf-8"))
            self.assertEqual(Path(worker_settings["token_dpapi_path"]).read_bytes(), b"test-credential-wrapped")
            settings["port"] = 0
            service = WorkService(private / "work", settings)
            tls = ssl.create_default_context(cafile=worker_settings["certificate"])
            scan = service.transport.connect
            release_scan = asyncio.Event()

            async def delayed_scan(link):
                await asyncio.wait_for(release_scan.wait(), timeout=5)
                await scan(link)

            service.transport.connect = delayed_scan
            port = await service.start()
            self.addAsyncCleanup(service.close)
            endpoint = f"wss://127.0.0.1:{port}/work/v1/connect"
            async with ClientSession() as client:
                with self.assertRaises(WSServerHandshakeError) as error:
                    await client.ws_connect(endpoint, headers={"Authorization": "Bearer wrong"}, ssl=tls)
                self.assertEqual(error.exception.status, 401)
                headers = {"Authorization": "Bearer " + sealed[0].decode()}
                async with client.ws_connect(endpoint, headers=headers, ssl=tls) as ws:
                    await ws.send_json(frame("hello", worker_id="smoke-worker",
                                             capabilities=["device.status", "screen.capture", "effect.play", "agent.sessions", "unknown.feature"]))
                    hello = await ws.receive_json(timeout=3)
                    self.assertEqual(hello["type"], "hello.ok")
                    self.assertIn("agent.sessions", service.transport.link.capabilities)
                    self.assertNotIn("unknown.feature", service.transport.link.capabilities)
                    connection = hello["connection_id"]
                    origin = Origin("qq", "test-provider", "test-bot", "test-peer", "private")
                    admin = Requester("p-admin", "a-admin", "room-admin", "global_admin")
                    with self.assertRaises(PermissionError):
                        await service.submit(admin, "admin-denied", "screen.capture", {"target": "desktop"}, origin)
                    person = Requester("p-normal", "a-normal", "room-normal", "member")
                    with self.assertRaises(PermissionError):
                        await service.submit(person, "member-denied", "effect.play", {"effect": "hearts"}, origin)
                    submission = asyncio.create_task(
                        service.submit(admin, "admin-screen", "screen.capture", {}, origin))
                    await asyncio.sleep(0)
                    self.assertFalse(submission.done())
                    release_scan.set()
                    request = await asyncio.wait_for(submission, timeout=5)
                    submit = await ws.receive_json(timeout=3)
                    self.assertEqual(submit["params"], {"target": "shared"})
                    self.assertEqual(submit["authorization"]["role"], "global_admin")
                    self.assertNotIn("a-admin", json.dumps(submit))
                    task_id = request["id"]
                    await ws.send_json(frame("task.accepted", connection_id=connection, task_id=task_id))
                    await ws.send_json(frame("task.event", connection_id=connection, task_id=task_id,
                                             seq=1, state="running"))
                    await ws.send_json(frame("task.event", connection_id=connection, task_id=task_id,
                                             seq=2, state="succeeded", result={"capture": "fixture"}))
                    for seq in (1, 2):
                        ack = await ws.receive_json(timeout=3)
                        self.assertEqual((ack["type"], ack["seq"]), ("task.ack", seq))
                    result = await service.owned(admin, task_id)
                    self.assertEqual((result["state"], result["seq"]), ("succeeded", 2))
                    other = Requester("p-other", "a-other", "room-other", "global_admin")
                    with self.assertRaises(PermissionError):
                        await service.owned(other, task_id)
                    await service.submit(admin, "active-revocation", "screen.capture", {}, origin)
                    active = await ws.receive_json(timeout=3)
                    (private / "work" / "revoked").touch()
                    self.assertIsNone(WorkService.configured(private))
                    with self.assertRaises(ConnectionError):
                        await service.submit(admin, "after-revocation", "screen.capture", {}, origin)
                    with self.assertRaises(WSServerHandshakeError) as revoked:
                        await client.ws_connect(endpoint, headers=headers, ssl=tls)
                    self.assertEqual(revoked.exception.status, 401)
                    withdrawal = await ws.receive_json(timeout=3)
                    self.assertEqual(withdrawal["type"], "grant.revoke")
                    self.assertEqual(withdrawal["grant_id"], active["authorization"]["grant_id"])
            await service.close()
            await asyncio.sleep(0)
