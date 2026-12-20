"""Desktop lifecycle races and daily controller status, without real processes."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_management import controller, desktop_controls, llbot_runtime
from fat_fish_management.lifecycle_lock import exclusive


class DesktopLifecycleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.instance = self.root / "instance"
        (self.instance / "private").mkdir(parents=True)
        (self.instance / "data").mkdir()

    def run_control(self, action):
        argv = ["desktop_controls.py", action, "--instance", str(self.instance),
                "--llbot-root", str(self.root)]
        with patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)), \
                patch("fat_fish_management.instance.require_verified_instance"):
            desktop_controls.main()

    def test_stop_waits_for_cold_start_and_does_not_require_platform_settings(self):
        calls = []
        busy = exclusive(self.instance, ".desktop-platform-lock")
        busy.__enter__()
        with patch.object(desktop_controls.time, "sleep", side_effect=lambda _: busy.__exit__(None, None, None)), \
                patch("fat_fish_management.manage.stop", side_effect=lambda _: calls.append("core")), \
                patch.object(llbot_runtime, "stop", side_effect=lambda _: calls.append("llbot")):
            self.run_control("stop")
        self.assertEqual(calls, ["core", "llbot"])

    def test_stop_is_bounded_and_does_not_retry_failed_body(self):
        with exclusive(self.instance, ".desktop-platform-lock"), \
                patch.object(desktop_controls.time, "monotonic", side_effect=[0, 121]), \
                self.assertRaises(RuntimeError):
            self.run_control("stop")
        with patch("fat_fish_management.manage.stop", side_effect=RuntimeError("stop failed")) as stop, \
                self.assertRaisesRegex(RuntimeError, "stop failed"):
            self.run_control("stop")
        stop.assert_called_once()

    def test_llbot_cannot_race_a_platform_change(self):
        with exclusive(self.instance, ".desktop-platform-lock"), \
                patch.object(desktop_controls, "ensure_llbot") as start, \
                patch.object(llbot_runtime, "stop") as stop:
            for action in ("llbot-start", "llbot-stop", "llbot"):
                with self.subTest(action=action), self.assertRaises(RuntimeError):
                    self.run_control(action)
        start.assert_not_called()
        stop.assert_not_called()

    def daily(self, enabled):
        path = self.instance / "data/cmd_config.json"
        path.write_text(json.dumps({"platform": [{"id": "feiyu-onebot", "enable": enabled}]}))
        initial = {"connected": False, "core_loaded": True, "memory_status": "ready"}
        with patch.object(controller, "verify_runtime_environment"), \
                patch.object(controller, "instance", return_value=self.instance), \
                patch.object(controller, "chat_python"), \
                patch.object(controller, "invoke", return_value={"onebot_connection": initial}), \
                patch.object(controller, "official_operation", return_value={"state": "running"}) as launch, \
                patch.object(controller, "read_protocol", return_value=dict(initial, connected=True)) as probe:
            result = controller.daily_start(self.root, {"instance": "instance"})
        self.assertEqual(launch.called, enabled)
        self.assertEqual(probe.called, enabled)
        self.assertTrue(result["complete"])
        self.assertEqual(result["qq_enabled"], enabled)
        self.assertEqual(result["connection"]["onebot"]["connected"], enabled)
        self.assertEqual(result["dashboard"]["onebot_connection"]["connected"], enabled)

    def test_daily_reads_connection_again_after_launch(self):
        self.daily(True)

    def test_daily_skips_disabled_qq(self):
        self.daily(False)
