import json
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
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

    def test_group_child_does_not_occupy_top_level_or_mask_real_command(self):
        from fat_fish_management.plugin_compatibility import CommandSnapshot
        self.main.write_text("@filter.command_group('group', alias={'g'})\ndef root(): pass\n"
                             "@root.command('status')\ndef child(): pass")
        row = inspect_package(self.plugin)
        self.assertEqual(set(row["commands"]), {"group", "g"})
        self.main.write_text("@filter.command('status')\ndef check(): pass")
        older = {"peer": {**row, "commands": ["status"]}}
        snapshot = CommandSnapshot()
        snapshot.record_child("peer", "status", ["group", "g"])
        self.assertFalse(inspect_package(self.plugin, installed=older, reserved=snapshot)["aliases"])
        snapshot.record("peer", "status", ["status"])
        self.assertEqual(inspect_package(self.plugin, installed=older, reserved=snapshot)["aliases"], {"status": "status1"})

    def test_source_redaction(self):
        self.assertEqual(source_key("https://example.org/a.git?token=test"), "https://example.org/a")
        with self.assertRaises(ValueError):
            source_key("https://name:password@example.org/a")

    def test_dependency_conflict(self):
        for req in ("packaging<0", "abc @ https://example.org/file", "-r local.txt"):
            self.req.write_text(req)
            with self.assertRaisesRegex(ValueError, "requirements.txt"):
                inspect_package(self.plugin)

    def test_provider_change_is_limited_to_current_message(self):
        body = ("@filter.on_llm_request()\n"
                "async def choose(self,event,req):\n"
                "    session = event.unified_msg_origin\n"
                "    await self.context.provider_manager.set_provider(name, kind, umo=session)")
        for arg in ("session", "event.unified_msg_origin"):
            self.main.write_text(body.replace("umo=session", "umo="+arg))
            self.assertEqual(inspect_package(self.plugin)["review"][0]["capability"], "session_provider")
        for unsafe in (body.replace(", umo=session", ""), body.replace("umo=session", "umo=other"),
                       body.replace("    await", "    session = None\n    await"),
                       body.replace("    await", "    async def nested():\n        await"),
                       body.replace("event.unified_msg_origin", "None")):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                self.main.write_text(unsafe)
                inspect_package(self.plugin)

    def test_native_sender_requires_unambiguous_import(self):
        header = "from astrbot.api.star import StarTools as Tools\n"
        call = "Tools.send_message(target, chain)"
        self.main.write_text(header + call)
        self.assertEqual([v["capability"] for v in inspect_package(self.plugin)["review"]], ["send_message"])
        for source in ("", "from third_party import Tools\n", header + "Tools = other\n",
                       header + "def f(Tools):\n    ", header + "class Tools: pass\n"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.main.write_text(source + call)
                inspect_package(self.plugin)

    def test_known_group_queries_warn_without_allowing_dynamic_actions(self):
        for action in ("get_group_info", "get_group_member_list"):
            with self.subTest(action=action):
                self.main.write_text(f"bot.call_action({action!r}, group_id=gid)")
                self.assertEqual([v["capability"] for v in inspect_package(self.plugin)["review"]], [action])

    def test_profile_updates_warn_and_direct_delivery_stays_restricted(self):
        self.main.write_text("bot.call_action('set_group_card', group_id=gid)\nbot.set_qq_profile(nickname=name)")
        self.assertEqual({v["capability"] for v in inspect_package(self.plugin)["review"]},
                         {"set_group_card", "set_qq_profile"})
        for action in ("send_group_msg", "send_private_msg", "send_msg"):
            self.main.write_text(f"bot.call_action({action!r}, message=data)")
            with self.assertRaisesRegex(ValueError, "收件人检查"):
                inspect_package(self.plugin)

    def test_risky_calls_and_commands(self):
        for code in ("bot.call_action(unknown)", "star_map[name] = p", "bot.send_group_msg()"):
            self.main.write_text(code)
            with self.assertRaisesRegex(ValueError, "main.py:1"):
                inspect_package(self.plugin)
        self.main.write_text("@filter.command('ping')\ndef f(): pass")
        from fat_fish_management.plugin_compatibility import CommandSnapshot
        peer = {"other": {"routes": [], "commands": ["ping"]}}
        state = CommandSnapshot()
        state.record("other", "ping", ["ping"])
        resolved = inspect_package(self.plugin, installed=peer, reserved=state)
        self.assertEqual(resolved["adjustment"], "command_conflict")
        self.assertEqual(resolved["aliases"], {"ping": "ping1"})
        self.assertEqual(peer["other"]["commands"], ["ping"])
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
        self.assertEqual(row["commands"], ["ping2", "ping4", "ping5"])
        state.record("fixture_plugin", "ping", {"ping5"})
        updated = inspect_package(self.plugin, installed=other, reserved=state)
        self.assertEqual(updated["aliases"], row["aliases"])

    def test_native_and_managed_alias_collisions_are_stable(self):
        from fat_fish_management.plugin_compatibility import CommandSnapshot
        self.main.write_text("@filter.command(command_name='name', alias={'nick','free'})\ndef f(): pass")
        state = CommandSnapshot({"nick", "name1"})
        state.record("peer", "other", {"other", "name", "nick1"})
        row = inspect_package(self.plugin, reserved=state)
        self.assertEqual(row["aliases"], {"name": "name2", "nick": "nick2"})
        self.assertEqual(row["commands"], ["free", "name2", "nick2"])
        state.record("fixture_plugin", "name", row["commands"])
        updated = inspect_package(self.plugin, installed={"fixture_plugin": row}, reserved=state)
        self.assertEqual(updated["aliases"], row["aliases"])
        self.assertEqual(updated["commands"], row["commands"])

    def test_overlay_only_updates_standalone_filter_and_leaves_shared_aliases(self):
        from fat_fish_management.plugin_overlay import apply_aliases
        shared = {"nick", "free"}
        def rule(parent):
            return SimpleNamespace(command_name="name", _original_command_name="name",
                                   alias=shared, parent_command_names=[parent],
                                   _cmpl_cmd_names=["cached"])
        command, subcommand = rule(""), rule("group")
        handler = SimpleNamespace(event_filters=[command, subcommand])
        for _ in range(2):
            apply_aliases(handler, {"name": "name1", "nick": "nick1"}, SimpleNamespace)
            self.assertEqual(command.command_name, "name1")
            self.assertEqual(command.alias, {"nick1", "free"})
            self.assertEqual(command._original_command_name, "name")
            self.assertIsNone(command._cmpl_cmd_names)
            self.assertEqual(shared, {"nick", "free"})
            self.assertIs(subcommand.alias, shared)
            self.assertEqual(subcommand.command_name, "name")
            self.assertEqual(subcommand._cmpl_cmd_names, ["cached"])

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
