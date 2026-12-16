import ast
import asyncio
import importlib
from pathlib import Path
import socket
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from fat_fish_management import plugin_service_adapter as adapter
from fat_fish_management.plugin_compatibility import BlockedOperation, inspect_package
from fat_fish_management.plugin_inventory import checksum, fingerprint


SOURCE = """
import asyncio
import threading
import uvicorn
import socket


class Service:
    def __init__(self, port):
        self.host, self.port = '0.0.0.0', port
        self.worker = None

    async def free(self, port):
        with socket.socket() as probe:
            return probe.connect_ex((self.host, port)) != 0

    async def begin(self):
        if not await self.free(self.port):
            await self._cleanup(self.port)
        self.worker = threading.Thread(target=self.run)
        self.worker.start()
        self.worker.join()

    async def _cleanup(self, port):
        await asyncio.create_subprocess_exec('taskkill', 'fake')
        await asyncio.create_subprocess_exec('kill', 'fake')

    def run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        uvicorn.Config(None, host=self.host, port=self.port)
        loop.close()
"""


class ServiceAdapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.instance = Path(tmp.name).resolve()
        self.name = "sample_service_app"
        self.folder = self.instance / "data/plugins" / self.name
        self.folder.mkdir(parents=True)
        (self.folder / "main.py").touch()
        self.path = self.folder / "private_ui.py"
        self.path.write_text(SOURCE, encoding="utf-8")
        files = fingerprint(self.folder)
        self.row = {"name": self.name, "adapter": "service_guard",
                    "managed_services": {"private_ui.py": adapter.detect("private_ui.py", ast.parse(SOURCE))},
                    "files": files, "sha256": checksum(files)}
        self.loaded = []
        self.enterContext(patch.dict(sys.modules, uvicorn=types.SimpleNamespace(
            Config=lambda app, **kw: self.loaded.append(kw))))
        self.enterContext(patch.object(sys, "path", [str(self.folder.parent), *sys.path]))
        self.addCleanup(adapter.deactivate, self.instance, self.name)

    def load(self):
        return importlib.import_module(self.name + ".private_ui")

    async def test_concurrent_start_and_retry_after_cancel(self):
        adapter.prepare(self.instance, self.name, self.row)
        service = self.load().Service(50101)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def probe(port):
            entered.set()
            await release.wait()
            await asyncio.sleep(0)
            return True

        service.free = probe
        task = asyncio.create_task(service.begin())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.gather(service.begin(), service.begin())
        self.assertEqual(self.loaded, [{"host": "127.0.0.1", "port": 50101}])

    async def test_port_busy_then_free_and_reload(self):
        initial = list(sys.meta_path)
        adapter.prepare(self.instance, self.name, self.row)
        with patch("asyncio.create_subprocess_exec", side_effect=AssertionError) as spawn:
            module = self.load()
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                service = module.Service(port)
                with self.assertLogs(module.__name__, level="WARNING"):
                    await service.begin()
                self.assertIsNone(service.worker)
                await service._cleanup(port)
                self.assertEqual(self.loaded, [])
                with self.assertRaises(RuntimeError):
                    service.run()
                async def unrelated_loop():
                    service.run()
                with self.assertRaises(RuntimeError):
                    await asyncio.to_thread(asyncio.run, unrelated_loop())
            adapter.prepare(self.instance, self.name, self.row)
            self.assertEqual(len(sys.meta_path), len(initial) + 1)
            service = importlib.reload(module).Service(port)
            await service.begin()
            spawn.assert_not_called()
            self.assertEqual(self.loaded, [{"host": "127.0.0.1", "port": port}])
        self.assertEqual(self.path.read_text(encoding="utf-8"), SOURCE)
        self.assertEqual(fingerprint(self.folder), self.row["files"])
        adapter.deactivate(self.instance, self.name)
        self.assertEqual(sys.meta_path, initial)
        with self.assertRaises(ImportError):
            module.__loader__.get_code(module.__name__)

    async def test_tampering_and_stale_code(self):
        adapter.prepare(self.instance, self.name, self.row)
        self.path.write_text(SOURCE + "\nraise AssertionError('should not execute')\n")
        with self.assertRaises(ImportError):
            self.load()
        self.path.write_text(SOURCE, encoding="utf-8")
        adapter.deactivate(self.instance, self.name)
        self.load()
        with self.assertRaises(ImportError):
            adapter.prepare(self.instance, self.name, self.row)

    async def test_scope_and_evidence(self):
        self.row["managed_services"]["private_ui.py"]["covered"].append([999, 0])
        with self.assertRaises(ImportError):
            adapter.prepare(self.instance, self.name, self.row)
        for broken in ("threading.Thread", "uvicorn.Config", "asyncio.new_event_loop", "await self.free"):
            with self.subTest(broken=broken):
                self.assertIsNone(adapter.detect("ui.py", ast.parse(SOURCE.replace(broken, "other"))))
        source = SOURCE.replace("asyncio.set_event_loop(loop)", "asyncio.set_event_loop(loop); unrelated.set_event_loop(loop)")
        tree = ast.parse(source)
        covered = adapter.detect("ui.py", tree)["covered"]
        unknown = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                       and ast.unparse(n.func).startswith("unrelated."))
        self.assertNotIn([unknown.lineno, unknown.col_offset], covered)

    async def test_unrelated_module(self):
        adapter.prepare(self.instance, self.name, self.row)
        other = self.folder.parent / "other_app"
        other.mkdir()
        (other / "private_ui.py").write_text("value = 42")
        self.assertEqual(importlib.import_module("other_app.private_ui").value, 42)

    async def test_preflight_still_rejects_independent_process_and_loop_changes(self):
        (self.folder / "metadata.yaml").write_text(f"name: {self.name}\nversion: 1")
        result = inspect_package(self.folder)
        self.assertEqual(result["managed_services"], self.row["managed_services"])
        self.assertEqual(result["adapter"], "service_guard")
        for call in ("asyncio.create_subprocess_exec('kill', 'other')", "asyncio.set_event_loop(other)"):
            with self.subTest(call=call), self.assertRaises(BlockedOperation):
                self.path.write_text(SOURCE + "\n" + call)
                inspect_package(self.folder)
