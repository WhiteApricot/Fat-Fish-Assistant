import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fat_fish_worker.artifacts import Artifacts, CONFIRMED_TTL, binary_frame
from fat_fish_worker import device
from fat_fish_worker.files import find, get, inspect, put
from fat_fish_worker.policy import WorkError, authorize
from fat_fish_worker.runtime import Context, Runtime
from fat_fish_worker.scripts import process_stream, run_process
from fat_fish_worker.store import Store


class WorkerTests(unittest.TestCase):
    def test_artifact_quota_reclaims_only_verified_deliveries_after_restart(self):
        with tempfile.TemporaryDirectory() as base, patch("fat_fish_worker.artifacts.MAX_STORE", 12):
            staging = Path(base)
            store = Artifacts(staging)
            delivered = store.publish_stream(BytesIO(b"report"), "report.txt", 6)
            pending = store.publish_stream(BytesIO(b"queued"), "queued.txt", 6)
            task, transfer = str(uuid4()), str(uuid4())
            ack = dict(task_id=task, transfer_id=transfer, artifact_id=delivered["artifact_id"],
                       offset=6, state="ready")
            identity = store.inspect_outgoing(delivered)
            with self.assertRaisesRegex(WorkError, "invalid_artifact_receipt"):
                store.confirm(task, delivered, dict(ack, offset=5), transfer, identity)
            with self.assertRaisesRegex(WorkError, "artifact_quota"):
                store.publish_stream(BytesIO(b"newest"), "new.txt", 6)
            store.confirm(task, delivered, ack, transfer, identity)

            reopened = Artifacts(staging)
            newest = reopened.publish_stream(BytesIO(b"newest"), "new.txt", 6)
            self.assertFalse(reopened.path(delivered["artifact_id"]).exists())
            self.assertEqual(reopened.path(pending["artifact_id"]).read_bytes(), b"queued")
            self.assertEqual(reopened.path(newest["artifact_id"]).read_bytes(), b"newest")
            with self.assertRaisesRegex(WorkError, "artifact_invalid"):
                reopened.inspect_outgoing(dict(pending, sha256="0" * 64))

    def test_old_receipts_expire_while_pending_artifacts_remain(self):
        with tempfile.TemporaryDirectory() as base:
            staging = Path(base)
            store = Artifacts(staging)
            delivered = store.publish_stream(BytesIO(b"ready"), "ready.txt", 5)
            pending = store.publish_stream(BytesIO(b"queue"), "queue.txt", 5)
            task, transfer = str(uuid4()), str(uuid4())
            ack = dict(task_id=task, transfer_id=transfer, artifact_id=delivered["artifact_id"],
                       offset=5, state="ready")
            with patch("fat_fish_worker.artifacts.time.time", return_value=1):
                store.confirm(task, delivered, ack, transfer, store.inspect_outgoing(delivered))

            with patch("fat_fish_worker.artifacts.time.time", return_value=CONFIRMED_TTL + 2):
                reopened = Artifacts(staging)
            self.assertFalse(reopened.path(delivered["artifact_id"]).exists())
            self.assertEqual(reopened.path(pending["artifact_id"]).read_bytes(), b"queue")

    def test_admin_only_share_safe_window_and_effect(self):
        settings = {"windows": {
            "shared": {"share_safe": True, "share_region": [2, 2, 8, 8]},
            "private": {"share_safe": False},
            "uncropped": {"share_safe": True},
        }}
        authorize(settings, "screen.capture", {"target": "shared"}, "global_admin")
        authorize(settings, "effect.play", {"effect": "hearts"}, "global_admin")
        for target in ("primary", "desktop", "private", "missing", "uncropped"):
            with self.subTest(target=target), self.assertRaises(WorkError):
                authorize(settings, "screen.capture", {"target": target}, "global_admin")
        for action in ("device.status", "file.get", "file.stat", "script.run", "agent.run"):
            with self.subTest(action=action), self.assertRaises(WorkError):
                authorize(settings, action, {}, "global_admin")
        for role in ("member", "stranger"):
            with self.assertRaises(WorkError):
                authorize(settings, "effect.play", {}, role)
        for target in ("all", "display:1"):
            with self.assertRaises(WorkError):
                authorize(settings, "effect.play", {"target": target}, "global_admin")

    @unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORK_NATIVE_TEST") == "1",
                         "explicit native Windows file transaction test")
    def test_confirmed_overwrite_requires_original_identity_and_rolls_back_on_revocation(self):
        from fat_fish_worker.artifacts import BLOCK

        with tempfile.TemporaryDirectory() as base:
            root = Path(base).resolve()
            original, replacement = root / "data.bin", root / "incoming.bin"
            original.write_bytes(b"original")
            replacement.write_bytes(b"b" * (BLOCK + 20))
            config = {"roots": {"fixture": str(root)}}
            stat_params = {"root": "fixture", "path": original.name}

            def approved():
                preview = inspect(config, stat_params, lambda: True)
                return dict(root="fixture", filename=original.name, overwrite=True,
                            expected_sha256=preview["sha256"], target_identity=preview["target_identity"])

            stale = approved()
            original.rename(root / "moved.bin")
            original.write_bytes(b"original")
            with self.assertRaisesRegex(WorkError, "target_changed"):
                put(config, stale, replacement, lambda: True)
            self.assertEqual(original.read_bytes(), b"original")

            checks = iter([True, True, True, True, False])
            with self.assertRaisesRegex(WorkError, "permission_denied"):
                put(config, approved(), replacement, lambda: next(checks, False))
            self.assertEqual(original.read_bytes(), b"original")

            fresh = approved()
            with original.open("r+b"):
                with self.assertRaisesRegex(WorkError, "target_busy"):
                    put(config, fresh, replacement, lambda: True)
            self.assertEqual(original.read_bytes(), b"original")

            receipt = put(config, approved(), replacement, lambda: True)
            self.assertTrue(receipt["overwritten"])
            self.assertEqual(original.read_bytes(), replacement.read_bytes())

    def test_shared_screenshot_excludes_every_pixel_outside_configured_region(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as base:
            artifacts = Artifacts(Path(base))
            screenshot = Image.new("RGB", (20, 20), "red")
            screenshot.paste("white", (5, 5, 15, 15))
            config = {"windows": {"shared": {"share_safe": True, "share_region": [5, 5, 10, 10]}}}
            with patch.object(device, "desktop_ready", return_value=True), patch.object(
                    device, "_capture_window", return_value=screenshot):
                result = device.capture(config, {"target": "shared"}, artifacts, shared_only=True)
            with Image.open(artifacts.path(result["artifact"]["artifact_id"])) as delivered:
                self.assertEqual(delivered.size, (10, 10))
                self.assertEqual(delivered.getextrema(), ((255, 255), (255, 255), (255, 255)))

    def test_durable_replay_and_restart_do_not_repeat_task(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "store.sqlite"
            store = Store(path)
            try:
                self.assertEqual(store.admit("task", "value"), "accepted")
                store.event("task", "running")
            finally:
                store.close()
            store = Store(path)
            try:
                self.assertEqual(store.admit("task", "value"), "duplicate")
                self.assertEqual(store.admit("task", "different"), "conflict")
                self.assertEqual([e["state"] for e in store.events("task", 0)], ["running", "outcome_unknown"])
            finally:
                store.close()

    def test_file_transfer_uses_temp_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base).resolve()
            staging = root / "staging"
            project = root / "project"
            project.mkdir()
            artifact_store = Artifacts(staging)
            content = "回执".encode()
            source = project / "notes.txt"
            source.write_bytes(content)
            config = {"roots": {"study": str(project)}}
            self.assertEqual(find(config, {"root":"study", "query":"NOTE"}, recursive=False)["items"][0]["path"],
                             "notes.txt")
            output = get(config, {"root":"study", "path":"notes.txt"}, artifact_store)
            self.assertEqual(artifact_store.path(output["artifact_id"]).read_bytes(), content)
            with self.assertRaises(WorkError):
                get(config, {"root":"study", "path":"../private"}, artifact_store)
            transfer = str(uuid4())
            artifact = str(uuid4())
            msg = dict(task_id=str(uuid4()), transfer_id=transfer, artifact_id=artifact, size=len(content),
                       sha256=hashlib.sha256(content).hexdigest())
            artifact_store.offer(msg)
            chunk = binary_frame(transfer, 0, content)
            self.assertEqual(artifact_store.chunk(chunk)["offset"], len(content))
            self.assertEqual(artifact_store.chunk(chunk)["offset"], len(content))
            artifact_store.commit(msg)
            data = artifact_store.path(artifact)
            put(config, {"root":"study", "filename":"second.txt"}, data, lambda: True)
            self.assertEqual((project / "second.txt").read_bytes(), content)
            with self.assertRaises(WorkError):
                put(config, {"root":"study", "filename":"second.txt"}, data, lambda: False)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_after_file_commit_reports_unknown(self):
        import threading

        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def commit():
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5)
            return {"path": "saved.txt"}

        with tempfile.TemporaryDirectory() as base:
            runtime = Runtime({}, Path(base))
            running = asyncio.create_task(runtime._thread(commit, commits=True))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                running.cancel()
                release.set()
                with self.assertRaises(WorkError) as caught:
                    await running
                self.assertEqual(caught.exception.code, "outcome_unknown")
            finally:
                release.set()
                await runtime.close()

    async def test_process_supervisor_runs_child(self):
        with tempfile.TemporaryDirectory() as base:
            result = await asyncio.wait_for(run_process([sys.executable, "-c", "print(29)"], cwd=base), 5)
            self.assertEqual(result["returncode"], 0)
            self.assertEqual(result["stdout"].strip(), b"29")

    async def test_process_close_collects_native_child_tree(self):
        import ctypes
        import os
        if os.name != "nt":
            self.skipTest("Win32 Job evidence")
        from ctypes import wintypes as w
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype, api.OpenProcess.argtypes = w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)
        api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = (w.HANDLE, w.DWORD), w.DWORD
        api.CloseHandle.argtypes = (w.HANDLE,)
        code = ("import subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(90)']); "
                "print(child.pid,flush=True); time.sleep(90)")
        handle = None
        try:
            with tempfile.TemporaryDirectory() as base:
                async with process_stream([sys.executable, "-c", code], cwd=base) as proc:
                    pid_line = await asyncio.wait_for(proc.stdout.readline(), 5)
                    handle = api.OpenProcess(0x00100000, False, int(pid_line))
                    self.assertTrue(handle)
                    self.assertEqual(api.WaitForSingleObject(handle, 0), 0x102)
                self.assertEqual(api.WaitForSingleObject(handle, 0), 0)
        finally:
            if handle:
                api.CloseHandle(handle)

    async def test_approval_binds_exact_pending_digest_and_is_single_use(self):
        with tempfile.TemporaryDirectory() as base:
            runtime = Runtime({}, Path(base))
            try:
                import time
                task = str(uuid4())
                runtime.store.admit(task, "fixture")
                runtime.connected = True
                scope = Context(runtime, task, time.monotonic() + 60, "agent.run", {}, "grant", 0, "owner")
                reply = asyncio.create_task(scope.request("waiting_approval", {"prompt": "Run registered test?"}))
                await asyncio.sleep(0)
                pending = runtime.store.events(task, 0)[-1]["result"]
                command = dict(type="task.approval", request_id=pending["request_id"], approved=True)
                with self.assertRaises(WorkError):
                    scope.reply({**command, "digest": "altered"})
                scope.reply({**command, "digest": pending["digest"]})
                with self.assertRaises(WorkError):
                    scope.reply({**command, "digest": pending["digest"]})
                self.assertIs(await reply, True)
            finally:
                await runtime.close()

    async def test_acceptance_and_immediate_cancel_preserve_receipts(self):
        with tempfile.TemporaryDirectory() as base:
            runtime = Runtime({}, Path(base))
            try:
                task = str(uuid4())
                msg = dict(task_id=task, message_id=str(uuid4()), action="device.status", params={},
                           authorization=dict(role="owner", grant_id="test", policy_revision=0, lease_seconds=120),
                           limits=dict(timeout_seconds=2, output_bytes=4096),
                           submit_by=(datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat())
                await runtime.submit(msg)
                active = runtime.jobs[task]
                runtime.stop(task)
                await active
                self.assertEqual(runtime.store.events(task, 0)[-1]["state"], "cancelled")
            finally:
                await runtime.close()


if __name__ == "__main__":
    unittest.main()
