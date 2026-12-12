"""Exercise the real Worker and FFA runtimes with Windows DPAPI and WSS."""
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
from statistics import quantiles
import subprocess
import sys
import tempfile
from threading import Event
from time import perf_counter
import unittest
from unittest.mock import patch as mock_patch
from uuid import uuid4

from aiohttp import ClientSession, WSServerHandshakeError

from fat_fish_management.setup_work import issue_invitation, provision
from fat_fish.work.commands import describe
from fat_fish.work.protocol import frame
from fat_fish.work.security import Requester
from fat_fish.work.service import Origin, WorkService

WORKER_SRC = Path(__file__).resolve().parents[1] / "worker" / "windows-worker" / "src"

GUI_FIXTURE = """
import sys
import tkinter

window = tkinter.Tk()
window.title(sys.argv[1])
window.geometry('360x240+100+100')
window.configure(bg='#003366')
window.after(100, lambda: print('ready', flush=True))
window.mainloop()
"""


async def wait_for(probe, timeout=12):
    async with asyncio.timeout(timeout):
        while True:
            value = probe()
            if value is not None:
                return value
            await asyncio.sleep(0.025)


@unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORK_NATIVE_TEST") == "1",
                     "explicit native Windows test")
class NativeWorkTests(unittest.IsolatedAsyncioTestCase):
    async def test_invitation_redeem_once_and_rotate_live_credential(self):
        sys.path.insert(0, str(WORKER_SRC))
        self.addCleanup(sys.path.remove, str(WORKER_SRC))
        from fat_fish_worker.__main__ import device_token
        from fat_fish_worker.pairing import redeem

        with tempfile.TemporaryDirectory(prefix="ffa-work-pairing-") as temporary:
            base = Path(temporary)
            private = base / "host/private"
            private.mkdir(parents=True)
            invitation = issue_invitation(private.parent, base / "initial.work-invite", "native-pair", 18741)
            raw = invitation.read_bytes()
            config_path = base / "worker/config.json"
            duplicate = base / "copied.work-invite"
            duplicate.write_bytes(raw)
            with self.assertRaises(ValueError):
                redeem(duplicate, config_path)
            redeem(invitation, config_path)
            self.assertFalse(invitation.exists())
            invitation.write_bytes(raw)
            with self.assertRaises(FileExistsError):
                redeem(invitation, base / "other/config.json")
            worker = json.loads(config_path.read_text(encoding="utf-8"))
            worker["roots"] = {"fixture": str(base)}
            config_path.write_text(json.dumps(worker), encoding="utf-8")
            old_token = device_token(worker)
            tls = ssl.create_default_context(cafile=worker["certificate"])
            server = WorkService.configured(private)
            bind = server.transport.start

            async def ephemeral(_port, context):
                return await bind(0, context)

            server.transport.start = ephemeral
            port = await server.start()
            endpoint = f"wss://127.0.0.1:{port}/work/v1/connect"

            async def hello(socket):
                await socket.send_json(frame("hello", worker_id="native-pair", capabilities=["device.status"]))
                return await socket.receive_json(timeout=3)

            try:
                async with ClientSession() as client:
                    old_headers = {"Authorization": "Bearer " + old_token}
                    async with client.ws_connect(endpoint, headers=old_headers, ssl=tls) as original:
                        self.assertEqual((await hello(original))["type"], "hello.ok")
                        owner = Requester("owner", "acct", "room", "owner")
                        row = await server.submit(owner, "native-rotate", "device.status", {},
                                                  Origin("qq", "fixture", "bot", "peer", "private"))
                        await original.receive_json(timeout=3)
                        renewed = issue_invitation(private.parent, base / "rotated.work-invite", "unused", 0,
                                                   rotate=True)
                        redeem(renewed, config_path)
                        self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["roots"], worker["roots"])
                        withdrawal = await original.receive_json(timeout=3)
                        self.assertEqual((withdrawal["type"], withdrawal["task_id"]), ("grant.revoke", row["id"]))
                        await original.receive(timeout=3)
                    with self.assertRaises(WSServerHandshakeError) as denied:
                        await client.ws_connect(endpoint, headers=old_headers, ssl=tls)
                    self.assertEqual(denied.exception.status, 401)
                    new_worker = json.loads(config_path.read_text(encoding="utf-8"))
                    self.assertEqual(new_worker["pairing_generation"], 2)
                    new_headers = {"Authorization": "Bearer " + device_token(new_worker)}
                    async with client.ws_connect(endpoint, headers=new_headers, ssl=tls) as next_link:
                        self.assertEqual((await hello(next_link))["type"], "hello.ok")
            finally:
                await server.close()

    async def test_real_pair_search_bidirectional_files_and_job(self):
        sys.path.insert(0, str(WORKER_SRC))
        self.addCleanup(sys.path.remove, str(WORKER_SRC))
        from fat_fish_worker.__main__ import device_token, instance_lock
        from fat_fish_worker.client import Client
        from fat_fish_worker.engines import EngineResult
        from fat_fish_worker.local_status import control
        from fat_fish_worker.runtime import Runtime

        with tempfile.TemporaryDirectory(prefix="ffa-work-native-") as temporary, ExitStack() as lifecycle:
            base = Path(temporary)
            private = base / "ffa/private"
            private.mkdir(parents=True)
            config_path = provision(private.parent, base / "worker", "native-check", 18741)
            worker_settings = json.loads(config_path.read_text(encoding="utf-8"))
            server_settings = json.loads((private / "ffa-work.json").read_text(encoding="utf-8"))
            server_settings["port"] = 0
            service = WorkService(private / "work", server_settings)
            data = bytes(range(256)) * 5000
            fixture = base / "fixture"
            fixture.mkdir()
            (fixture / "native.bin").write_bytes(data)
            research = base / "outside-file-roots" / "Training"
            research.mkdir(parents=True)
            (research / "epoch20.log").write_bytes(b"TRAINING_EPOCH_20")
            (research / "epoch200.log").write_bytes(b"wrong epoch")
            script = fixture / "child.py"
            script.write_text("print('FFA_WORK_NATIVE_OK')\n", encoding="utf-8")
            failing = fixture / "failing.py"
            failing.write_text("import sys\nprint('FFA_WORK_EXPECTED_FAILURE', file=sys.stderr)\nsys.exit(7)\n",
                               encoding="utf-8")
            worker_settings.update(
                roots={"fixture": str(fixture)},
                project_search={"roots": [str(research.parent)]},
                engines={"codex": {"enabled": True, "workspaces": {"fixture": str(fixture)}}},
                scripts={alias: {"path": str(source), "executable": sys.executable, "cwd": str(fixture),
                                 "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
                         for alias, source in (("marker", script), ("failing", failing))},
            )
            if os.getenv("FFA_WORK_PATCH_TEST") == "1":
                git = shutil.which("git.exe")
                self.assertTrue(git, "git.exe is required for the explicit patch test")
                project = fixture / "git-project"
                project.mkdir()
                tracked = project / "sample.txt"
                original, changed = b"fixture native old\n", b"fixture native patched\n"

                def git_bytes(*args):
                    return subprocess.check_output([git, "-C", str(project), "-c", "core.autocrlf=false",
                                                    "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                                    *args], env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                                                                    GIT_CONFIG_GLOBAL="NUL"))

                git_bytes("init", "-q")
                tracked.write_bytes(original)
                git_bytes("add", "sample.txt")
                git_bytes("commit", "-qm", "Initial fixture", "--no-gpg-sign")
                base_commit = git_bytes("rev-parse", "HEAD").decode().strip()
                tracked.write_bytes(changed)
                patch = fixture / "synthetic.patch"
                patch.write_bytes(git_bytes("diff", "--binary", "--", "sample.txt"))
                tracked.write_bytes(original)
                worker_settings.update(git=git, workspaces={"patch-demo": str(project)})
            window = None
            if os.getenv("FFA_WORK_GUI_TEST") == "1":
                title = "FFA Work synthetic shared fixture"
                window = await asyncio.create_subprocess_exec(sys.executable, "-c", GUI_FIXTURE, title,
                                                              stdout=asyncio.subprocess.PIPE)

                async def close_fixture():
                    if window.returncode is None:
                        window.terminate()
                    await window.wait()

                self.addAsyncCleanup(close_fixture)
                self.assertEqual((await asyncio.wait_for(window.stdout.readline(), 8)).strip(), b"ready")
                worker_settings["windows"] = {"shared": {
                    "title": title, "executable": sys.executable, "share_safe": True,
                    "share_region": [16, 40, 180, 100],
                }}
                worker_settings["effects"] = {"enabled": True}
            port = await service.start()
            worker_settings["url"] = f"wss://127.0.0.1:{port}/work/v1/connect"
            lifecycle.enter_context(instance_lock(base / "state"))
            worker = Client(Runtime(worker_settings, base / "state"), device_token(worker_settings))
            child = asyncio.create_task(worker.run())
            origin = Origin("qq", "fixture", "bot", "peer", "private")
            owner = Requester("owner", "owner-account", "private-fixture", "owner")

            async def submit(action, params, *, upload=None, requester=owner):
                entry = await service.submit(requester, str(uuid4()), action, params, origin, upload=upload)
                task = entry["id"]

                def finished():
                    latest = service.store.get(task)
                    return latest if latest["state"] in {"succeeded", "failed", "rejected", "outcome_unknown"} else None

                result = await wait_for(finished)
                self.assertEqual(result["state"], "succeeded", result)
                return task, json.loads(result["result"])

            async def artifact_for(task, result):
                artifact = result["artifact"]
                return await wait_for(lambda: service.store.artifact(task, artifact["artifact_id"]))

            stopped = False
            try:
                await wait_for(lambda: service.transport.link)
                _, status = await submit("device.status", {})
                self.assertGreater(status["free_bytes"], 0)
                patch_bytes = b"diff --git a/demo.txt b/demo.txt\n--- a/demo.txt\n+++ b/demo.txt\n@@ -1 +1 @@\n-a\n+b\n"
                captured = EngineResult("完成测试配置修改（SHA-256: 1a2b3c4d）。", "engine-fixture")
                with mock_patch("fat_fish_worker.workspace_edit.run_isolated_edit",
                                return_value=(captured, "a" * 40, patch_bytes)):
                    task, result = await submit("agent.run", {
                        "engine": "codex", "mode": "app", "workspace_id": "fixture",
                        "goal": "fixture edit", "edit_workspace": True,
                    })
                patch_record = await artifact_for(task, result)
                report = await artifact_for(task, {"artifact": result["public_report"]})
                self.assertEqual(("workspace.patch", "agent-reply.md"), (patch_record["filename"], report["filename"]))
                self.assertEqual(patch_bytes, Path(patch_record["path"]).read_bytes())
                self.assertEqual("完成测试配置修改。".encode("utf-8"), Path(report["path"]).read_bytes())
                self.assertNotIn(task, {row["id"] for row in service.store.missing_artifacts("native-check")})
                _, names = await submit("file.find", {"root": "fixture", "query": "native.bin"})
                self.assertIn("native.bin", json.dumps(names))
                task, result = await submit("file.get", {"root": "fixture", "path": "native.bin"})
                received = await artifact_for(task, result)
                self.assertEqual(Path(received["path"]).read_bytes(), data)
                with self.assertRaises(PermissionError):
                    await service.submit(Requester("admin", "admin-acct", "another-room", "global_admin"),
                                         str(uuid4()), "project.lookup", {"operation": "get", "query": "epoch20"}, origin)
                task, result = await submit("project.lookup", {"operation": "get", "project": "Training", "query": "epoch20"})
                received = await artifact_for(task, result)
                self.assertEqual(Path(received["path"]).read_bytes(), b"TRAINING_EPOCH_20")
                source = base / "incoming.bin"
                source.write_bytes(data[::-1])
                upload = dict(artifact_id=str(uuid4()), path=str(source), filename="incoming.bin",
                              size=len(data), sha256=hashlib.sha256(data[::-1]).hexdigest(),
                              content_type="application/octet-stream")
                await submit("file.put", {"root": "fixture", "filename": "incoming.bin",
                                          "artifact_id": upload["artifact_id"]}, upload=upload)
                self.assertEqual((fixture / "incoming.bin").read_bytes(), data[::-1])
                if os.getenv("FFA_WORK_OVERWRITE_TEST") == "1":
                    _, identity = await submit("file.stat", {"root": "fixture", "path": "incoming.bin"})
                    replacement = base / "replacement.bin"
                    replacement.write_bytes(data)
                    next_upload = dict(upload, path=str(replacement), artifact_id=str(uuid4()),
                                       sha256=hashlib.sha256(data).hexdigest())
                    _, stored = await submit("file.put", {
                        "root": "fixture", "filename": "incoming.bin", "artifact_id": next_upload["artifact_id"],
                        "overwrite": True, "expected_sha256": identity["sha256"],
                        "target_identity": identity["target_identity"],
                    }, upload=next_upload)
                    self.assertTrue(stored["overwritten"])
                    self.assertEqual((fixture / "incoming.bin").read_bytes(), data)
                task, script_result = await submit("script.run", {"script_id": "marker", "args": {}})
                log = await artifact_for(task, script_result)
                self.assertIn(b"FFA_WORK_NATIVE_OK", Path(log["path"]).read_bytes())
                failed = await service.submit(owner, str(uuid4()), "script.run",
                                              {"script_id": "failing", "args": {}}, origin)
                failed_task = failed["id"]
                failure = await wait_for(lambda: service.store.get(failed_task)
                                         if service.store.get(failed_task)["state"] == "failed" else None)
                failure_result = json.loads(failure["result"])
                self.assertEqual((failure["code"], failure_result["returncode"]), ("script_failed", 7))
                self.assertIn("脚本退出码 7", describe(failure, details=True))
                failure_log = await artifact_for(failed_task, failure_result)
                self.assertIn(b"FFA_WORK_EXPECTED_FAILURE", Path(failure_log["path"]).read_bytes())
                if os.getenv("FFA_WORK_PATCH_TEST") == "1":
                    artifact = worker.runtime.artifacts.publish(patch)
                    _, applied = await submit("workspace.apply", {
                        "workspace_id": "patch-demo", "base_commit": base_commit,
                        "artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"],
                    })
                    self.assertTrue(applied["applied"])
                    self.assertEqual(tracked.read_bytes(), changed)
                if window is not None:
                    from PIL import Image
                    admin = Requester("test-admin", "admin-account", "admin-private", "global_admin")
                    capture, image_result = await submit("screen.capture", {}, requester=admin)
                    image_receipt = await artifact_for(capture, image_result)
                    with Image.open(image_receipt["path"]) as image:
                        self.assertEqual(image.size, (180, 100))
                    for effect in ("hearts", "fireworks"):
                        _, animated = await submit("effect.play", {"effect": effect, "seconds": 1},
                                                  requester=admin)
                        self.assertEqual(animated["disposition"], "started")
                        await asyncio.sleep(1.1)
                    if os.getenv("FFA_WORK_LATENCY_TEST") == "1":
                        timings = {"status": [], "shared_capture": [], "acceptance": []}
                        for _ in range(30):
                            start = perf_counter()
                            await submit("device.status", {})
                            timings["status"].append(perf_counter() - start)
                            start = perf_counter()
                            capture, result = await submit("screen.capture", {}, requester=admin)
                            await artifact_for(capture, result)
                            timings["shared_capture"].append(perf_counter() - start)
                            start = perf_counter()
                            row = await service.submit(owner, str(uuid4()), "device.status", {}, origin)
                            await wait_for(lambda: service.store.get(row["id"])["state"] != "pending_submit" or None)
                            timings["acceptance"].append(perf_counter() - start)
                        limits = {"status": 2, "shared_capture": 5, "acceptance": 2}
                        p95 = {item: round(quantiles(samples, n=20, method="inclusive")[-1], 3)
                               for item, samples in timings.items()}
                        print("Work loopback latency P95 in seconds:", p95, flush=True)
                        for item, actual in p95.items():
                            self.assertLessEqual(actual, limits[item], item)
                entered, release = Event(), Event()
                confirm = worker.runtime.artifacts.confirm

                def hold_receipt(*args):
                    # Leave a real SQLite handle active while the CLI requests shutdown.
                    with worker.runtime.artifacts._receipts() as db:
                        db.execute("SELECT COUNT(*) FROM confirmed").fetchone()
                        entered.set()
                        if not release.wait(8):
                            raise TimeoutError("test did not release the artifact receipt")
                    confirm(*args)

                worker.runtime.artifacts.confirm = hold_receipt
                try:
                    last, last_result = await submit("file.get", {"root": "fixture", "path": "native.bin"})
                    await artifact_for(last, last_result)
                    await wait_for(lambda: True if entered.is_set() else None)
                    control(base / "state", "shutdown")
                    await wait_for(lambda: True if not (base / "state/local-control/active").exists() else None)
                    self.assertFalse(child.done())
                finally:
                    release.set()
                await asyncio.wait_for(asyncio.shield(child), 5)
                stopped = True
            finally:
                child.cancel()
                worker_result = (await asyncio.gather(child, return_exceptions=True))[0]
                await service.close()
                if not stopped and not isinstance(worker_result, asyncio.CancelledError):
                    raise AssertionError("Worker exited during its smoke test") from worker_result
