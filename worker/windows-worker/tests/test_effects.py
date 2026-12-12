import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish_worker.effects import Overlay, parameters
from fat_fish_worker.policy import WorkError, authorize


SETTINGS = {"effects": {"enabled": True}}


class OverlayTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_requires_first_frame_and_lifetime_is_owned(self):
        entered = asyncio.Event()
        frame = asyncio.Event()
        stopped = asyncio.Event()
        desktop = asyncio.Lock()
        overlay = Overlay(desktop)
        effect = {"effect": "floating", "texts": ['"内容" 不解析为命令'], "position": "bottom-right"}

        async def process(argv, *, cwd, output_bytes, process_input, on_stdout):
            try:
                self.assertTrue(argv[-1].endswith("overlay.ps1"))
                self.assertEqual(json.loads(process_input)["texts"], effect["texts"])
                entered.set()
                await frame.wait()
                on_stdout(b"FFA_EFFECT_READY\r\n")
                await asyncio.Future()
            finally:
                stopped.set()

        with (
            patch("fat_fish_worker.effects.os", SimpleNamespace(environ={"SystemRoot": "C:/Windows"})),
            patch("fat_fish_worker.effects.desktop_ready", return_value=True),
            patch("fat_fish_worker.effects.notification_block", return_value=None),
            patch("fat_fish_worker.effects.run_process", side_effect=process),
        ):
            pending = asyncio.create_task(overlay.play(SETTINGS, effect))
            await asyncio.wait_for(entered.wait(), 2)
            self.assertFalse(pending.done())
            frame.set()
            self.assertEqual(await pending, {"disposition": "started", "effect": "floating", "target": "primary"})
            self.assertTrue(desktop.locked())
            self.assertEqual((await overlay.play(SETTINGS, effect))["reason"], "desktop_busy")
            await overlay.close()
            self.assertTrue(stopped.is_set())
            self.assertFalse(desktop.locked())

    async def test_exit_without_paint_never_claims_it_started(self):
        overlay = Overlay(asyncio.Lock())
        with (
            patch("fat_fish_worker.effects.os", SimpleNamespace(environ={"SystemRoot": "C:/Windows"})),
            patch("fat_fish_worker.effects.desktop_ready", return_value=True),
            patch("fat_fish_worker.effects.notification_block", return_value=None),
            patch("fat_fish_worker.effects.run_process", return_value={"returncode": 0}),
        ):
            with self.assertRaisesRegex(WorkError, "render_failed"):
                await overlay.play(SETTINGS, {"effect": "hearts"})
        self.assertEqual(await overlay.play({"effects": {"enabled": True, "quiet": True}}, {"effect": "fireworks"}),
                         {"disposition": "suppressed", "reason": "local_preference"})

    def test_narrow_parameters_and_admin_display_fence(self):
        params = {"effect": "danmaku", "texts": ["一", "二", "三"], "speed": 180,
                  "font": "微软雅黑", "size": 36, "color": "#222222", "border": "#000000"}
        self.assertEqual(parameters(params)["seconds"], 8)
        self.assertEqual(parameters(dict(params, seconds=60))["seconds"], 60)
        self.assertEqual(len(parameters(dict(params, texts=["x"] * 40))["texts"]), 40)
        authorize(SETTINGS, "effect.play", params, "global_admin")
        with self.assertRaises(WorkError):
            authorize(SETTINGS, "effect.play", dict(params, target="all"), "global_admin")
        for invalid in (dict(params, title="extra"), dict(params, seconds=True), dict(params, seconds=61),
                        {"effect": "hearts", "seconds": 60}, dict(params, texts=["\u0000"]),
                        dict(params, texts=["x"] * 41), {"effect": "floating", "texts": ["x"] * 6},
                        dict(params, theme="not platform independent")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(WorkError, "invalid_argument"):
                parameters(invalid)

    def test_floating_only_preserves_explicit_lines(self):
        params = {"effect": "floating", "texts": ["第一行\r\n\r\n第二行", "长" * 100]}
        self.assertEqual(parameters(params)["texts"], ["第一行\n\n第二行", "长" * 100])
        for effect in ("danmaku", "popup"):
            with self.assertRaisesRegex(WorkError, "invalid_argument"):
                parameters({"effect": effect, "texts": ["第一行\n第二行"]})
        with self.assertRaisesRegex(WorkError, "invalid_argument"):
            parameters({"effect": "floating", "texts": ["a\x00b"]})
