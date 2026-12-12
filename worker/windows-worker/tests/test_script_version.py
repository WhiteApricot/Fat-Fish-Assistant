import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_worker import scripts, window_capture
from fat_fish_worker.policy import WorkError


@unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
class Versions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.target = self.base / "入口 script.py"
        self.target.write_text("import sibling; print(sibling.value); raise SystemExit(7)")
        (self.base / "sibling.py").write_text("value = 35")
        self.spec = scripts.approved_spec(dict(path=str(self.target), cwd=str(self.base), executable=sys.executable))

    async def execute(self, **args):
        return await scripts.run_script({"scripts": {"test": self.spec}}, dict(script_id="test", args=args), 1000)

    async def test_stable_entry(self):
        original = scripts.run_process

        async def attempt(*args, **kwargs):
            with self.assertRaises(OSError):
                self.target.write_text("raise SystemExit(1)")
            with self.assertRaises(OSError):
                self.target.rename(self.base / "changed.py")
            return await original(*args, **kwargs)

        with patch.object(scripts, "run_process", attempt):
            result = await self.execute()
        self.assertEqual((result["stdout"].strip(), result["returncode"]), ("35", 7))
        self.target.write_text("raise SystemExit(1)")
        with self.assertRaisesRegex(WorkError, "target_changed"):
            await self.execute()
        self.spec = scripts.approved_spec(self.spec)
        self.spec["executable_sha256"] = "0" * 64
        with self.assertRaisesRegex(WorkError, "target_changed"):
            await self.execute()

    async def test_legacy_config_still_locks_interpreter(self):
        self.spec.pop("executable_sha256")
        self.assertEqual((await self.execute())["returncode"], 7)

    async def test_timeout_releases_entry(self):
        self.target.write_text("import time; time.sleep(60)")
        self.spec = scripts.approved_spec(self.spec)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.execute(), .3)
        self.target.write_text("pass")

    async def test_powershell_parameters(self):
        target = self.base / "中文 script.ps1"
        target.write_text("param([string]$Value)\nWrite-Output $Value\nexit 6")
        executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.spec = scripts.approved_spec(dict(path=str(target), cwd=str(self.base), executable=str(executable),
            kind="powershell", prefix=["-NoProfile", "-NonInteractive", "-File"], parameters={"Value": ["two words"]}))
        result = await self.execute(Value="two words")
        self.assertEqual((result["stdout"].strip(), result["returncode"]), ("two words", 6), result["stderr"])


class Window(unittest.IsolatedAsyncioTestCase):
    async def test_blocking_helper_timeout_and_cancel(self):
        config = {"windows": {"example": {}}}
        original = scripts.run_process

        async def blocked(*_, **kwargs):
            return await original([sys.executable, "-c", "import time;time.sleep(60)"], cwd=kwargs["cwd"])

        with patch.object(scripts, "run_process", blocked):
            args = config, {"target": "example"}, None, False, lambda: True
            with self.assertRaisesRegex(WorkError, "capture_timeout"):
                await window_capture.capture(*args, timeout=.25)
            task = asyncio.create_task(window_capture.capture(*args))
            await asyncio.sleep(.2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertEqual((await original([sys.executable, "-c", "pass"], cwd=Path.cwd()))["returncode"], 0)

    async def test_changed_window_or_desktop_blocks_publish(self):
        config = {"windows": {"demo": {}}}
        result = dict(returncode=0, stdout=b'{"identity":[1,2]}\nfixture')
        with patch.object(scripts, "run_process", return_value=result), \
                patch.object(window_capture.device, "desktop_ready", side_effect=[False, True]), \
                patch.object(window_capture.device, "_window", return_value=(3, 2)):
            for error in ("desktop_locked", "target_changed"):
                with self.assertRaisesRegex(WorkError, error):
                    await window_capture.capture(config, {"target": "demo"}, None, False, lambda: True)
