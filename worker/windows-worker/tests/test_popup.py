import asyncio
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fat_fish_worker.effects import Overlay, parameters
from fat_fish_worker.policy import WorkError


class NativePopupTests(IsolatedAsyncioTestCase):
    def test_popup_parameters(self):
        payload = {"effect": "popup", "texts": ["请选择"], "buttons": ["一", "二"],
                   "width": 440, "height": 280, "position": "bottom-right"}
        self.assertEqual(parameters(payload)["seconds"], 45)
        for change in ({"buttons": ["A"] * 5}, {"width": 200}, {"height": 800}, {"target": "all"}):
            with self.subTest(change=change), self.assertRaises(WorkError):
                parameters({**payload, **change})

    async def test_click_waits_after_initial_ready(self):
        popup = Overlay(asyncio.Lock())
        clicked = asyncio.Event()
        started = AsyncMock()

        async def run(argv, **options):
            self.assertTrue(argv[-1].endswith("native_popup.ps1"))
            options["on_stdout"](b"FFA_EFFECT_READY")
            await clicked.wait()
            return {"returncode": 0, "stdout": b"FFA_EFFECT_READY\nFFA_POPUP_RESULT selected:2\n"}

        with patch.dict(os.environ, {"SystemRoot": os.environ.get("SystemRoot", "C:/Windows")}), \
                patch("fat_fish_worker.effects.desktop_ready", return_value=True), \
                patch("fat_fish_worker.effects.notification_block", return_value=None), \
                patch("fat_fish_worker.effects.run_process", run):
            operation = asyncio.create_task(popup.play({"effects": {"enabled": True}},
                {"effect": "popup", "texts": ["Choose"], "buttons": ["A", "B"]}, started=started))
            for _ in range(12):
                if started.await_count:
                    break
                await asyncio.sleep(0)
            started.assert_awaited_once_with({"effect": "popup", "target": "primary", "disposition": "started"})
            self.assertFalse(operation.done())
            clicked.set()
            result = await operation
        self.assertEqual(result, {"effect": "popup", "target": "primary", "disposition": "selected", "button_index": 2})
