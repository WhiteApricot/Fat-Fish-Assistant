"""Exercise partial Work attachment transfers across fresh Windows WSS connections."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fat_fish_management.setup_work import provision
from fat_fish.work.protocol import CHUNK_LIMIT, block
from fat_fish.work.security import Requester
from fat_fish.work.service import ArtifactUpload, Origin, WorkService
from fat_fish.work.store import WorkStore
from test_work_native import WORKER_SRC, wait_for


class WorkUploadFencingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dropped_ack_does_not_hide_committed_result_or_repeat_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = WorkService(Path(temporary), {"worker_id": "pc", "token_sha256": "0" * 64})
            owner = Requester("owner", "fixture-owner", "fixture-private", "owner")
            row, _ = service.store.create("source", owner, "pc", "device.status", {}, {})
            link = SimpleNamespace(worker_id="pc", send=AsyncMock(side_effect=ConnectionError()))
            service.transport.link = link
            service.notify = Mock()
            event = dict(type="task.event", task_id=row["id"], message_id=str(uuid4()),
                         seq=1, state="succeeded", result={})
            with self.assertRaises(ConnectionError):
                await service.receive(link, event)
            service.notify.assert_called_once_with(row["id"])
            link.send.side_effect = None
            await service.receive(link, event)
            service.notify.assert_called_once_with(row["id"])

    def test_reconnect_requests_failed_script_logs_only_for_verified_exit_class(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = WorkStore(Path(temporary) / "work.sqlite")
            owner = Requester("owner", "fixture-owner", "fixture-private", "owner")
            expected = set()
            for action, state, code, returncode, accepted in (
                ("file.get", "succeeded", None, 0, True),
                ("script.run", "failed", "script_failed", 7, True),
                ("script.run", "failed", "script_failed", 0, False),
                ("script.run", "failed", "script_failed", True, False),
                ("script.run", "failed", "execution_timeout", 7, False),
                ("script.run", "cancelled", "script_failed", 7, False),
                ("file.get", "failed", "script_failed", 7, False),
            ):
                row, _ = store.create(str(uuid4()), owner, "pc", action, {}, {})
                store.event(row["id"], "pc", 1, state, {"code": code, "result": {
                    "returncode": returncode, "artifact": {"artifact_id": str(uuid4())},
                }})
                if accepted:
                    expected.add(row["id"])
            self.assertEqual({row["id"] for row in store.missing_artifacts("pc")}, expected)

    async def test_acknowledgement_is_bound_to_active_link_task_artifact_and_offset(self):
        service = WorkService.__new__(WorkService)
        active_link, old_link = object(), object()
        service.transport = SimpleNamespace(link=active_link)
        task_id, artifact_id, transfer_id = (str(uuid4()) for _ in range(3))
        queue = asyncio.Queue()
        service.uploads = {transfer_id: ArtifactUpload(active_link, task_id, artifact_id, 10, queue,
                                                       asyncio.current_task())}
        ack = dict(type="artifact.ack", task_id=task_id, artifact_id=artifact_id,
                   transfer_id=transfer_id, offset=10, state="ready")
        await service.receive(old_link, ack)
        self.assertTrue(queue.empty())
        for invalid in (dict(task_id=str(uuid4())), dict(artifact_id=str(uuid4())), dict(offset=6)):
            with self.assertRaises(ValueError):
                await service.receive(active_link, ack | invalid)
            self.assertTrue(queue.empty())
        await service.receive(active_link, ack)
        self.assertEqual(queue.get_nowait(), ack)


@unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORK_NATIVE_TEST") == "1",
                     "explicit native Windows reconnect test")
class NativeWorkResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_bidirectional_transfer_resumes_from_durable_block_after_real_tcp_abort(self):
        sys.path.insert(0, str(WORKER_SRC))
        self.addCleanup(sys.path.remove, str(WORKER_SRC))
        from fat_fish_worker.__main__ import device_token
        from fat_fish_worker.client import Client
        from fat_fish_worker.runtime import Runtime

        with tempfile.TemporaryDirectory(prefix="ffa-work-resume-") as temporary:
            base = Path(temporary)
            private = base / "ffa/private"
            private.mkdir(parents=True)
            config = provision(private.parent, base / "worker", "resume-native", 18741)
            settings = json.loads(config.read_text(encoding="utf-8"))
            server = json.loads((private / "ffa-work.json").read_text(encoding="utf-8"))
            server["port"] = 0
            service = WorkService(private / "work", server)
            fixture = base / "fixture"
            fixture.mkdir()
            data = bytes(range(256)) * 16384
            (fixture / "download.bin").write_bytes(data)
            port = await service.start()
            settings.update(roots={"fixture": str(fixture)}, url=f"wss://127.0.0.1:{port}/work/v1/connect")
            worker = Runtime(settings, base / "state")
            child = asyncio.create_task(Client(worker, device_token(settings)).run())
            owner = Requester("owner", "fixture-owner", "fixture-private", "owner")
            origin = Origin("qq", "fixture", "bot", "peer", "private")
            try:
                first = await wait_for(lambda: service.transport.link)
                download_offsets = []
                offered_offsets = []
                receive = service.transport.receive

                async def interrupt_download(link, message):
                    if not isinstance(message, bytes):
                        if link is not first and message["type"] == "artifact.offer":
                            partial = service.artifacts.transfers.get(message["transfer_id"])
                            offered_offsets.append(partial.offset if partial else 0)
                        return await receive(link, message)
                    transfer, offset, _ = block(message)
                    await receive(link, message)
                    download_offsets.append((link, offset))
                    if len(download_offsets) == 1:
                        self.assertEqual(service.artifacts.transfers[transfer].offset, CHUNK_LIMIT)
                        link.socket._req.transport.abort()

                service.transport.receive = interrupt_download
                params = {"root": "fixture", "path": "download.bin"}
                row = await service.submit(owner, "download-request", "file.get", params, origin)
                task = row["id"]
                receipt = await wait_for(lambda: service.store.get(task)["result"]
                                         if service.store.get(task)["state"] == "succeeded" else None)
                artifact_id = json.loads(receipt)["artifact"]["artifact_id"]
                artifact = await wait_for(lambda: service.store.artifact(task, artifact_id))
                self.assertEqual(Path(artifact["path"]).read_bytes(), data)
                resumed = [offset for link, offset in download_offsets if link is not first]
                self.assertGreaterEqual(resumed[0], CHUNK_LIMIT)
                self.assertEqual(resumed[0], offered_offsets[0])
                duplicate = await service.submit(owner, "download-request", "file.get", params, origin)
                self.assertEqual(duplicate["id"], task)
                self.assertEqual(1, sum(event["state"] == "running" for event in worker.store.events(task, 0)))
                service.transport.receive = receive

                upload_offsets = []
                chunk = worker.artifacts.chunk

                def interrupt_upload(message):
                    entry = chunk(message)
                    _, offset, _ = block(message)
                    upload_offsets.append((service.transport.link, offset))
                    if len(upload_offsets) == 1:
                        self.assertEqual(entry["offset"], CHUNK_LIMIT)
                        upload_offsets[0][0].socket._req.transport.abort()
                    return entry

                worker.artifacts.chunk = interrupt_upload
                incoming = base / "incoming.bin"
                incoming.write_bytes(data[::-1])
                upload = dict(artifact_id=str(uuid4()), path=str(incoming), filename="uploaded.bin", size=len(data),
                              sha256=hashlib.sha256(data[::-1]).hexdigest(), content_type="application/octet-stream")
                row = await service.submit(owner, "upload-request", "file.put", {
                    "root": "fixture", "filename": "uploaded.bin", "artifact_id": upload["artifact_id"],
                }, origin, upload=upload)
                await wait_for(lambda: "succeeded" if service.store.get(row["id"])["state"] == "succeeded" else None)
                self.assertEqual((fixture / "uploaded.bin").read_bytes(), data[::-1])
                upload_link = upload_offsets[0][0]
                self.assertEqual(next(offset for link, offset in upload_offsets if link is not upload_link),
                                 CHUNK_LIMIT)
            finally:
                child.cancel()
                await asyncio.gather(child, return_exceptions=True)
                await service.close()
