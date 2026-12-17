import ast
import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


class CoreMigrationTests(unittest.IsolatedAsyncioTestCase):
    def test_single_plugin_and_stable_reminder_location(self):
        plugins = ROOT / "plugins"
        self.assertEqual([p.parent.name for p in plugins.glob("fat_fish_*/main.py")], ["fat_fish_core"])
        module = ast.parse((plugins / "fat_fish_core/main.py").read_text("utf8"))
        self.assertEqual(sum(isinstance(defn, ast.ClassDef) for defn in module.body), 1)
        reminder = (ROOT / "src/fat_fish/integrations/core/reminders.py").read_text("utf8")
        self.assertIn("data/plugin_data/fat_fish_reminders", reminder)
        self.assertIn("ffa-p2f-reminders", reminder)

    @unittest.skipUnless(importlib.util.find_spec("astrbot"), "requires pinned host")
    async def test_partial_failure_disable_and_cleanup(self):
        from plugins.fat_fish_core.main import FatFishGuard
        from fat_fish.integrations.core import health, forwards, reminders
        from astrbot.core import sp

        routes = [("/unrelated", None, [], "")]
        ctx = SimpleNamespace(registered_web_apis=routes, register_web_api=lambda *row: routes.append(row))
        plugin = FatFishGuard(ctx)
        plugin._initialize_guard = AsyncMock()
        with (patch.object(sp, "global_get", AsyncMock(return_value=["data.plugins.fat_fish_reminders.main"])),
              patch.object(health.FatFishHealth, "initialize", AsyncMock()),
              patch.object(health.FatFishHealth, "terminate", AsyncMock()),
              patch.object(reminders.FatFishReminders, "initialize", AsyncMock()) as reminder,
              patch.object(forwards.FatFishForwards, "initialize", AsyncMock(side_effect=RuntimeError())),
              patch.object(forwards.FatFishForwards, "terminate", AsyncMock()) as stop):
            for _ in range(2):
                await plugin.initialize()
                self.assertEqual(len(routes), 2)
                self.assertEqual((await plugin.status())["data"], {"reminders":"disabled","forwards":"unavailable"})
                plugin.health.last_check = time.monotonic()
                plugin.health.snapshot = {"memory_status":"ready"}
                self.assertEqual((await plugin.status())["data"]["memory_status"], "ready")
                plugin.health.last_check -= 30
                self.assertNotIn("memory_status", (await plugin.status())["data"])
                await plugin.terminate()
                self.assertEqual(len(routes), 1)
                self.assertFalse(plugin.guard_ready)
            reminder.assert_not_awaited()
            self.assertEqual(stop.await_count, 2)
