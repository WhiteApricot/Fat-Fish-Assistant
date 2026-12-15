import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from fat_fish_management.plugin_compatibility import inspect_package, source_key
from fat_fish_management.plugin_inventory import PROTECTED, identifier
from fat_fish_management.plugin_wheels import DIRECTORY


class Compatibility(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plugin = self.root / "stage"
        self.plugin.mkdir()
        self.meta = self.plugin / "metadata.yaml"
        self.meta.write_text("name: fixture_plugin\nversion: 1")
        self.main = self.plugin / "main.py"
        self.main.write_text("raise AssertionError('never import')")
        self.req = self.plugin / "requirements.txt"

    def test_protected_names(self):
        for name in (*PROTECTED, "Fat_Fish_Core", "class", "../plugin"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                identifier(name)

    def test_inspection_and_host(self):
        self.assertEqual(inspect_package(self.plugin)["trial"], "not_run")
        self.meta.write_text("name: fixture_plugin\nversion: 1\nastrbot_version: '>=5'")
        with self.assertRaisesRegex(ValueError, "AstrBot"):
            inspect_package(self.plugin)

    def test_source_redaction(self):
        self.assertEqual(source_key("https://example.org/a.git?token=test"), "https://example.org/a")
        with self.assertRaises(ValueError):
            source_key("https://name:password@example.org/a")

    def test_dependency_conflict(self):
        for req in ("packaging<0", "abc @ https://example.org/file", "-r local.txt"):
            self.req.write_text(req)
            with self.assertRaisesRegex(ValueError, "requirements.txt"):
                inspect_package(self.plugin)

    def test_risky_calls_and_commands(self):
        for code in ("bot.call_action(unknown)", "star_map[name] = p", "bot.send_group_msg()"):
            self.main.write_text(code)
            with self.assertRaisesRegex(ValueError, "main.py:1"):
                inspect_package(self.plugin)
        self.main.write_text("@filter.command('ping')\ndef f(): pass")
        from fat_fish_management.plugin_compatibility import CommandSnapshot, NativeConflict
        peer = {"other": {"routes": [], "commands": ["ping"]}}
        state = CommandSnapshot()
        state.record("other", "ping", ["ping"])
        with self.assertRaises(NativeConflict):
            inspect_package(self.plugin, installed=peer, reserved=state)
        state = CommandSnapshot()
        state.record("other", "ping", ["pong"])
        resolved = inspect_package(self.plugin, installed=peer, reserved=state)
        self.assertEqual(resolved["adjustment"], "stale_receipt")
        self.assertFalse(resolved["aliases"])
        row = inspect_package(self.plugin, reserved=CommandSnapshot({"ping"}))
        self.assertEqual(row["aliases"], {"ping": "ping1"})

    def test_process_control_has_priority_over_thread_setup(self):
        self.main.write_text("asyncio.set_event_loop(loop)\nasyncio.create_subprocess_exec('taskkill', *args)")
        with self.assertRaisesRegex(ValueError, "结束系统进程"):
            inspect_package(self.plugin)

    def test_short_alias_skips_registered_and_declared_names(self):
        self.main.write_text("@filter.command('ping', alias={'ping2'})\ndef f(): pass\n"
                             "@filter.command('ping4')\ndef g(): pass")
        from fat_fish_management.plugin_compatibility import CommandSnapshot
        state = CommandSnapshot({"ping"})
        state.record("other", "PING3", {"PING3"})
        other = {"other": {"routes": [], "commands": ["ping1"]}}
        row = inspect_package(self.plugin, installed=other, reserved=state)
        self.assertEqual(row["aliases"], {"ping": "ping5"})
        self.assertEqual(row["commands"], ["ping4", "ping5"])
        state.record("fixture_plugin", "ping", {"ping5"})
        updated = inspect_package(self.plugin, installed=other, reserved=state)
        self.assertEqual(updated["aliases"], row["aliases"])

    def test_local_wheel_install(self):
        self.req.write_text("ffa-test-isolated-lib==1.0")
        wheel = self.root / "ffa_test_isolated_lib-1.0-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as z:
            z.writestr("ffa_test_isolated_lib/__init__.py", "raise AssertionError")
            z.writestr("ffa_test_isolated_lib-1.0.dist-info/METADATA",
                       "Name: ffa-test-isolated-lib\nVersion: 1.0\nRequires-Dist: packaging>=1\n")
        row = inspect_package(self.plugin, wheelhouse=self.root)
        self.assertIn("packaging", row["dependencies"])
        self.assertIn("ffa-test-isolated-lib", row["wheels"])
        self.assertIn(DIRECTORY + "/ffa_test_isolated_lib/__init__.py", row["files"])
        self.assertEqual(row["modules"], ["ffa_test_isolated_lib"])

    def test_patch_manifest(self):
        import hashlib
        repo = Path(__file__).resolve().parents[1]
        source = json.loads((repo / "manifests/sources.json").read_bytes())[0]
        patch = (repo / source["patches"]).read_bytes()
        self.assertEqual(hashlib.sha256(patch).hexdigest(), source["patch_sha256"])
        rows = json.loads(patch)
        self.assertEqual(len(rows), source["changes"])
        self.assertIn("astrbot/core/star/star_manager.py", [row["path"] for row in rows])
