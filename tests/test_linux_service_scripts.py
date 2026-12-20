"""Linux user-service lifecycle contracts, without touching a real user manager."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from Linux import admin


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux service manager")
class LinuxServices(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.base = root / "opt"
        self.state = root / "data"
        self.instance = self.state / "instance"
        (self.instance / "private").mkdir(parents=True)
        self.release = self.base / "releases/r1"
        self.release.mkdir(parents=True)
        (self.release / "payload-manifest.json").write_text("[]")
        (self.instance / "instance.json").write_text(json.dumps({"release": str(self.release)}))
        self.enterContext(patch.multiple(admin, BASE=self.base, STATE=self.state, INSTANCE=self.instance))

    def test_shell_parses_and_panel_survives_core_stop(self):
        scripts = Path(admin.__file__).parent
        for script in scripts.glob("*.sh"):
            subprocess.run(["bash", "-n", str(script)], check=True)
        panel = (scripts / "fat-fish-panel.service").read_text()
        core = (scripts / "fat-fish-core.service").read_text()
        self.assertNotIn("fat-fish-core.service", panel)
        self.assertIn("DelegateSubgroup=ffa-host", core)
        self.assertIn("Delegate=cpu memory pids", core)
        self.assertNotIn("panel.env", core)
        self.assertIn("WantedBy=default.target", panel)

    def test_configure_targets_only_selected_release_and_keeps_password(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with patch.object(admin.storage, "require_verified_instance"):
            admin.configure("r1")
            env = self.state / "panel.env"
            first = env.read_bytes()
            admin.configure("r1")
            self.assertEqual(first, env.read_bytes())
            self.assertEqual(env.stat().st_mode & 0o077, 0)
            self.assertEqual((self.base / "current").resolve(), self.release)
            panel = json.loads((self.instance / "private/panel.json").read_text())
            self.assertEqual(panel["unit"], "fat-fish-core.service")
            self.assertEqual(panel["port"], 6210)
            with self.assertRaises(ValueError):
                admin.configure("another")
            env.chmod(0o644)
            with self.assertRaises(ValueError):
                admin.configure("r1")

    def test_unverified_backup_blocks_upgrade(self):
        candidate = self.release.with_name("r2")
        candidate.mkdir()
        (candidate / "payload-manifest.json").write_text("[]")
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with (patch.object(sys, "argv", ["admin.py", "upgrade", "r2"]),
              patch.object(admin, "verify_linux_core_host"),
              patch.object(admin.storage, "_backup_locked"),
              patch.object(admin.storage, "restore", side_effect=ValueError("incompatible")),
              patch.object(admin.manage, "_activate_locked") as activate):
            with self.assertRaisesRegex(ValueError, "incompatible"):
                admin.main()
            activate.assert_not_called()

    def test_traversal_and_linked_versions_are_rejected(self):
        (self.base / "linked").symlink_to(self.release)
        for name in ("..", "../other", "linked", "/tmp", ".hidden", "x;y"):
            with self.assertRaises(ValueError):
                admin.child(self.base, name)

class LinuxPanelControls(unittest.TestCase):
    def setUp(self):
        from fat_fish_management import desktop_controls as controls

        self.controls = controls
        self.unit = "fat-fish-core.service"
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.instance = Path(tmp.name).resolve()
        (self.instance / "private").mkdir()
        (self.instance / "data").mkdir()
        self.path = self.instance / "data/cmd_config.json"
        self.path.write_text(json.dumps({"platform": [{"type": "lark", "enable": False}]}))

    def test_systemctl_is_fixed_and_argument_only(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            for unit in ("other.service", "-t", "fat-fish-core;restart.service"):
                with self.assertRaises(ValueError):
                    self.controls._systemctl(unit, "start")
            run.assert_not_called()
            self.controls._systemctl(self.unit, "start")
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/systemctl", "--user", "--no-ask-password", "start", self.unit])

    def test_llbot_follows_only_its_registered_core(self):
        panel = self.instance / "private/panel.json"
        with (patch.object(self.controls, "_unit_state", return_value="inactive"),
              patch.object(self.controls, "_systemctl") as call):
            for registered in ("fat-fish-core@other.service", self.unit):
                panel.write_text(json.dumps(dict(unit=registered, llbotUnit="ffa-llbot.service")))
                self.controls.select_service_platforms(self.instance, self.unit, "start", ["lark"])
                expected = [(self.unit, "start")]
                if registered == self.unit:
                    expected.append(("ffa-llbot.service", "stop"))
                self.assertEqual([r.args for r in call.call_args_list], expected)
                call.reset_mock()

    def test_selection_requires_clean_stop_and_explicit_restart(self):
        select = self.controls.select_service_platforms
        with (patch.object(self.controls, "_unit_state", return_value="active") as state,
              patch.object(self.controls, "_systemctl") as call):
            for invalid in (["lark", "lark"], ["qq"]):
                with self.assertRaises(ValueError):
                    select(self.instance, self.unit, "restart", invalid)
            with self.assertRaises(RuntimeError):
                select(self.instance, self.unit, "start", ["lark"])
            call.assert_not_called()
            state.return_value = "inactive"
            dirty = self.instance / "private/DIRTY"
            dirty.touch()
            with self.assertRaises(RuntimeError):
                select(self.instance, self.unit, "start", ["lark"])
            dirty.unlink()
            self.assertFalse(json.loads(self.path.read_text())["platform"][0]["enable"])
            state.side_effect = ["active", "inactive"]
            select(self.instance, self.unit, "restart", ["lark"])
            self.assertEqual([row.args for row in call.call_args_list],
                             [(self.unit, "stop"), (self.unit, "start")])
            self.assertTrue(json.loads(self.path.read_text())["platform"][0]["enable"])
