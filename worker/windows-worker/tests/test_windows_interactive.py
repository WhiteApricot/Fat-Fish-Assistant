"""Interactive desktop probe; run with FFA_WORKER_INTERACTIVE_TEST=1 locally."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

from PIL import Image

from fat_fish_worker.artifacts import Artifacts
from fat_fish_worker.device import capture, desktop_ready, monitors
from fat_fish_worker.effects import Overlay, notification_block
from fat_fish_worker.scripts import process_stream


@unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORKER_INTERACTIVE_TEST") == "1",
                     "explicit interactive Windows test")
class WindowsDesktopTests(unittest.IsolatedAsyncioTestCase):
    async def test_effects_play_on_all_and_named_displays(self):
        if not desktop_ready() or notification_block():
            self.skipTest("Windows desktop suppresses the overlay")
        displays = monitors()
        self.assertTrue(displays)
        config = {"effects": {"enabled": True}}
        overlay = Overlay(asyncio.Lock())
        try:
            for target in ("all", next(iter(displays))):
                with self.subTest(target=target):
                    result = await overlay.play(config, {"effect": "hearts", "seconds": 1, "target": target})
                    if result.get("reason") == "reduced_motion":
                        self.skipTest("Windows reduced motion suppresses the overlay")
                    self.assertEqual(result, {"disposition": "started", "effect": "hearts", "target": target})
                    self.assertEqual((await overlay.job)["returncode"], 0)
        finally:
            await overlay.close()

    async def test_share_only_captures_registered_window_region(self):
        import tkinter
        if not desktop_ready():
            self.skipTest("unlocked Windows interactive desktop is unavailable")
        with tempfile.TemporaryDirectory() as base:
            base = Path(base)
            label = "Worker Test Window " + uuid4().hex[:12]
            source = base / "fixture.py"
            source.write_text(
                "import tkinter,sys\n"
                "app=tkinter.Tk()\n"
                "app.title(sys.argv[1])\n"
                "app.geometry('340x200+60+60')\n"
                "app.configure(background='#40a070')\n"
                "app.update()\nprint('ready',flush=True)\napp.mainloop()\n",
                encoding="utf-8",
            )
            config = {"windows": {"shared": {
                "title": label, "executable": str(Path(sys.executable).resolve()), "share_safe": True,
                "share_region": [70, 70, 100, 60],
            }}}
            artifacts = Artifacts(base / "artifacts")
            async with process_stream([sys.executable, str(source), label], cwd=base) as child:
                self.assertEqual((await asyncio.wait_for(child.stdout.readline(), 8)).strip(), b"ready")
                result = await asyncio.to_thread(capture, config, {"target": "shared"}, artifacts,
                                                 shared_only=True)
            with Image.open(artifacts.path(result["artifact"]["artifact_id"])) as frame:
                self.assertEqual(frame.size, (100, 60))
                red, green, blue = frame.getpixel((50, 20))
                self.assertGreater(green, red + 25)
                self.assertGreater(green, blue + 10)
