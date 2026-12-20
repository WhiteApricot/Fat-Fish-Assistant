"""Isolated installation and panel wiring without live services."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from Linux import llbot


class LinuxLLBot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.zip = self.home / "fixture.zip"
        self.dest = self.home / "install"
        with zipfile.ZipFile(self.zip, "w") as package:
            package.writestr("bin/llbot/package.json", '{"version":"9.0.13"}')
            package.writestr("bin/llbot/llbot.js", "// fake")

    def test_unexpected_zip_not_installed(self):
        with self.assertRaises(ValueError):
            llbot.prepare(self.zip, self.dest)
        self.assertFalse(self.dest.exists())

    def test_bind_from_empty_qq_keeps_model_and_lark_and_does_not_rotate(self):
        native = self.home / "data/cmd_config.json"
        native.parent.mkdir()
        original = dict(platform=[dict(type="lark", enable=True)], provider=[dict(id="other")])
        native.write_text(json.dumps(original))
        routes = self.home / "private/ffa-communication.json"
        routes.parent.mkdir()
        routes.write_text(json.dumps(dict(schema=2, providers=[dict(platform="lark")])))
        self.home = self.home.resolve()
        llbot.bind(self.home, "12345")
        first = native.read_bytes()
        cfg = json.loads(first)
        self.assertEqual(cfg["provider"], original["provider"])
        self.assertEqual(cfg["platform"][:1], original["platform"])
        self.assertEqual(cfg["platform"][1]["ws_reverse_host"], "127.0.0.1")
        auth = routes.parent / "llbot-auth.txt"
        auth.write_text("fixture.client")
        self.assertEqual(llbot.direct_environment(self.home, auth)["NTQQ_ACCOUNT"], "12345")
        llbot.bind(self.home, "12345")
        with self.assertRaises(ValueError):
            llbot.bind(self.home, "54321")
        (routes.parent / "RUNNING").touch()
        with self.assertRaises(ValueError):
            llbot.bind(self.home, "12345")
        self.assertEqual(native.read_bytes(), first)

    def test_attach_revalidates_credentials_and_detach_works_when_missing(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with patch.object(llbot, "environment", side_effect=ValueError("credential")), \
                patch.object(llbot, "register_panel") as register, \
                patch.object(sys, "argv", ["llbot.py", "attach"]):
            with self.assertRaises(ValueError):
                llbot.main()
            register.assert_not_called()
            sys.argv[-1] = "detach"
            llbot.main()
            register.assert_called_once_with(llbot.INSTANCE, False)

    def test_disabled_qq_skips_service_without_reading_credentials(self):
        path = self.home / "data/cmd_config.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(platform=[dict(type="aiocqhttp", enable=False)])))
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with patch.object(llbot, "INSTANCE", self.home), patch.object(llbot, "environment") as env, \
                patch.object(sys, "argv", ["llbot.py", "start"]):
            llbot.main()
            env.assert_not_called()

    def test_one_time_install_preserves_credentials(self):
        with patch.object(llbot, "DIGEST", hashlib.sha256(self.zip.read_bytes()).hexdigest()):
            llbot.prepare(self.zip, self.dest)
            password = self.dest / "bin/llbot/data/webui_token.txt"
            first = password.read_text()
            self.assertGreater(len(first), 20)
            with self.assertRaises(ValueError):
                llbot.prepare(self.zip, self.dest)
            self.assertEqual(password.read_text(), first)

    def test_optional_panel_registration(self):
        panel = self.home / "private/panel.json"
        panel.parent.mkdir()
        original = dict(unit="fat-fish-core.service", port=6210)
        panel.write_text(json.dumps(original))
        llbot.register_panel(self.home, True)
        self.assertEqual(json.loads(panel.read_text())["llbotUnit"], "ffa-llbot.service")
        llbot.register_panel(self.home, False)
        self.assertEqual(json.loads(panel.read_text()), original)

    def test_service_has_no_secrets_on_command_line(self):
        script = Path(llbot.__file__).with_name("ffa-llbot.service").read_text(encoding="utf8")
        self.assertIn("UMask=0077", script)
        self.assertIn("NoNewPrivileges=yes", script)
        self.assertNotIn("TOKEN", script)
        self.assertIn("StandardOutput=null", script)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux service controller")
    def test_lifecycle_includes_only_registered_service(self):
        src = Path(llbot.__file__).parent
        target = self.home / "Linux"
        target.mkdir()
        for name in ("ffa.sh", "ffa-llbot.service"):
            (target / name).write_bytes((src / name).read_bytes())
        (target / "common.sh").write_text(
            'core=fat-fish-core.service\npanel=fat-fish-panel.service\n'
            'system() { echo "$@"; }\nfail() { exit 1; }\n'
        )

        def run(action):
            return subprocess.run(["bash", "Linux/ffa.sh", action], cwd=self.home,
                                  env={**os.environ, "HOME": str(self.home)},
                                  check=True, text=True, capture_output=True).stdout.strip()

        self.assertEqual(run("start"), "start fat-fish-core.service")
        unit = self.home / ".config/systemd/user/ffa-llbot.service"
        unit.parent.mkdir(parents=True)
        unit.write_bytes((src / unit.name).read_bytes())
        for action in ("start", "restart", "stop"):
            self.assertEqual(run(action), f"{action} fat-fish-core.service ffa-llbot.service")
            self.assertEqual(run("llbot-" + action), f"{action} ffa-llbot.service")
        self.assertEqual(run("disable"), "disable fat-fish-core.service ffa-llbot.service fat-fish-panel.service")
        self.assertEqual(run("panel-stop"), "stop fat-fish-panel.service")
        unit.write_text("# older trial unit")
        for action in ("start", "enable", "backup"):
            with self.assertRaises(subprocess.CalledProcessError):
                run(action)
        self.assertEqual(run("stop"), "stop fat-fish-core.service")
