from contextlib import closing, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fat_fish_worker.__main__ import instance_lock, main
from fat_fish_worker.local_status import control, set_control_session
from fat_fish_worker.policy import WorkError
from fat_fish_worker.runtime import Context, Runtime
from fat_fish_worker.store import Store
from fat_fish_worker import workspaces


class LocalFeaturesTests(unittest.IsolatedAsyncioTestCase):
    def test_edit_human_details_use_status_but_json_keeps_raw_diagnostics(self):
        summary = "旧 SHA-256: 0deedabc。新 SHA-256: 1deedabc。验证通过。"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            with closing(Store(state / "worker.sqlite3")) as store:
                for extra, status in (
                    ({"patch": {"sha256": "f" * 64}}, "已生成代码补丁"),
                    ({"edit_workspace": True}, "本轮未生成代码补丁"),
                    ({"tool_receipts": [{"tool": "write_file"}]}, "本轮未生成代码补丁"),
                    ({}, summary),
                ):
                    task = str(uuid4())
                    store.admit(task, "fixture")
                    store.event(task, "succeeded", result={"engine": "dsh", "summary": summary, **extra})
                    for mode in ("--text", "--json"):
                        output = StringIO()
                        args = ["worker", "--state", str(state), "--show", task, mode]
                        with patch("sys.argv", args), redirect_stdout(output):
                            main()
                        if mode == "--json":
                            self.assertEqual(json.loads(output.getvalue())["event"]["result"]["summary"], summary)
                        else:
                            self.assertIn(status, output.getvalue())
                            if extra:
                                self.assertNotIn("SHA", output.getvalue())
                                self.assertNotIn("验证", output.getvalue())

    def test_local_control_only_accepts_its_actions_and_valid_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(ValueError):
                control(base, "start-shell")
            with self.assertRaises(ValueError):
                control(base, "stop", "../test")
            session = str(uuid4())
            set_control_session(base, session)
            with self.assertRaisesRegex(ValueError, "Worker 未运行"):
                control(base, "shutdown")
            with instance_lock(base):
                control(base, "pause")
            files = list((base / "local-control").glob("*.json"))
            self.assertEqual(len(files), 1)
            packet = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual(packet["action"], "pause")
            self.assertEqual(packet["session"], session)
            self.assertIsInstance(packet["issued"], int)

    async def test_local_commands_keep_submission_order_and_shutdown_revokes_immediately(self):
        import asyncio
        import time

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            runtime = Runtime({}, state)
            task = str(uuid4())
            context = Context(runtime, task, time.monotonic() + 30, "file.put", {}, "grant", 1, "owner")
            runtime.contexts[task] = context
            job = asyncio.create_task(asyncio.sleep(10))
            runtime.jobs[task] = job
            context.started = True
            folder = state / "local-control"
            folder.mkdir()

            def queue_control(name, action, order, session):
                (folder / (name + ".json")).write_text(
                    json.dumps(dict(action=action, issued=order, session=session)), encoding="utf-8"
                )

            try:
                queue_control("ffffffff-ffff-ffff-ffff-ffffffffffff", "pause", 10, runtime.control_session)
                queue_control("00000000-0000-0000-0000-000000000000", "resume", 11, runtime.control_session)
                queue_control(str(uuid4()), "shutdown", 12, str(uuid4()))
                self.assertTrue(runtime.local_control())
                self.assertFalse(runtime.paused)
                self.assertTrue(context.authorized())

                queue_control(str(uuid4()), "shutdown", 20, runtime.control_session)
                self.assertFalse(runtime.local_control())
                self.assertFalse(context.authorized())
                self.assertTrue(runtime.paused)
                with self.assertRaises(asyncio.CancelledError):
                    await job
            finally:
                await runtime.close()

    async def test_patch_must_match_exact_base_and_artifact_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "artifact"
            contents = b"synthetic patch"
            source.write_bytes(contents)
            ctx = SimpleNamespace(
                live=lambda: True,
                runtime=SimpleNamespace(artifacts=SimpleNamespace(path=lambda _key: source)),
            )
            base = "f" * 40
            params = {"workspace_id": "demo", "artifact_id": "approved",
                      "sha256": hashlib.sha256(contents).hexdigest(), "base_commit": base}
            config = {"workspaces": {"demo": str(root)}, "git": str(root / "git.exe")}
            root_bytes = str(root).encode()
            with patch.object(workspaces, "_git", new=AsyncMock(side_effect=[
                root_bytes, base.encode(), b"", b"", root_bytes, base.encode(), b"", b"",
            ])) as runner:
                result = await workspaces.apply(config, params, ctx)
                self.assertTrue(result["applied"])
                self.assertEqual(runner.await_args.kwargs["patch"], contents)
            with patch.object(workspaces, "_git", new=AsyncMock(side_effect=[
                root_bytes, b"e" * 40, b"",
            ])) as runner:
                with self.assertRaises(WorkError) as fault:
                    await workspaces.apply(config, params, ctx)
                self.assertEqual(fault.exception.code, "target_changed")
                self.assertEqual(runner.await_count, 3)
