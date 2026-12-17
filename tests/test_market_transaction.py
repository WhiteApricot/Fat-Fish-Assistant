"""Native lifecycle with synthetic modules, no credentials or platform."""
import os
import shutil
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fat_fish_management import plugin_transaction as market
from fat_fish_management.instance import seal_release, verify_plugins, copy_plugin_resources


class Manager:
    def __init__(self, instance):
        self.plugin_store_path = instance / "data/plugins"
        self.config = instance / "data/config/demo_config.json"
        self.context = SimpleNamespace(get_registered_star=lambda name: self.plugin)
        self.plugin_config_path = self.config.parent
        self.values = {"author/demo": {"key": "saved"}, "author/other": {"key": "other"}}
        self.plugin = None
        self.failed_plugin_dict = {}
        self.fail = False

    async def range_get_async(self, scope, plugin_id):
        return [SimpleNamespace(key=k, value={"val": v}) for k, v in self.values[plugin_id].items()]

    async def put_async(self, scope, plugin_id, key, value):
        self.values[plugin_id][key] = value

    async def _cleanup_plugin_optional_artifacts(self, **kwargs):
        if kwargs["delete_config"]:
            self.config.unlink(missing_ok=True)
        if kwargs["delete_data"]:
            for folder in ("plugin_data", "plugins_data"):
                target = self.plugin_store_path.parent / folder / kwargs["root_dir_name"]
                if target.exists():
                    shutil.rmtree(target)
            self.values[kwargs["plugin_id"]].clear()

    def _cleanup_plugin_state(self, name):
        self.plugin = None

    async def _terminate_plugin(self, plugin):
        self.terminated = plugin

    def _rebuild_failed_plugin_info(self):
        pass

    async def load(self, specified_dir_name):
        directory = self.plugin_store_path / specified_dir_name
        if not market.check_import(specified_dir_name, directory):
            raise AssertionError
        if self.fail:
            self.config.write_text("broken")
            self.fail = False
            return False, "load failed"
        self.plugin = SimpleNamespace(name=specified_dir_name, root_dir_name=specified_dir_name, reserved=False, repo="demo")
        return True, ""


async def simulate_native(manager, **options):
    """Exercise the receipt context around an upstream lifecycle test double."""
    async with market.transaction(manager, **options) as staged:
        target = manager.plugin_store_path / "demo"
        if manager.plugin:
            await manager._terminate_plugin(manager.plugin)
        manager._cleanup_plugin_state("demo")
        if target.exists():
            shutil.rmtree(target)
        if options.get("remove"):
            await staged.cleanup(manager, root_dir_name="demo", plugin_label="demo", plugin_id="author/demo",
                                 delete_config=options.get("delete_config", False),
                                 delete_data=options.get("delete_data", False))
        elif staged:
            shutil.move(str(staged), target)
            ok, reason = await manager.load("demo")
            if not ok:
                raise ValueError(reason)
            return {"name": "demo", "repo": manager.plugin.repo}


class Market(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.release = self.root / "release"
        self.package = self.root / "staging"
        self.manager = Manager(self.root)
        for folder in ("private", "data/plugins", "data/config", "release/plugins", "staging"):
            (self.root / folder).mkdir(parents=True)
        seal_release(self.release)
        (self.root / "instance.json").write_text(json.dumps({"release": str(self.release)}))
        self.code = self.package / "main.py"
        self.code.write_text("pass")
        (self.package / "metadata.yaml").write_text("name: demo\nversion: 1")
        self.enterContext(patch.dict(os.environ, FEIYU_RUNTIME_ROOT=str(self.root),
                                     FEIYU_SOURCE_ROOT=str(self.release / "src")))

    async def install(self):
        return await simulate_native(self.manager, staged=self.package)

    async def test_generated_route_install_and_reload(self):
        import sys
        from types import ModuleType
        from unittest.mock import AsyncMock
        from fat_fish_management import plugin_overlay as overlay
        from fat_fish_management.plugin_inventory import inventory, fingerprint
        self.manager._pm_lock = object()
        self.code.write_text("""import os
from PIL import Image
def render(uid):
    image = Image.new('RGB', (1, 1))
    target = os.path.join(os.path.dirname(__file__), f'report_{uid}.png')
    image.save(target)
    return target
""")
        (self.package / "report_logo.png").write_bytes(b"asset")
        code = 'def matches(name): return name.startswith("report_") and name.endswith(".png")'
        fake = SimpleNamespace(_complete=AsyncMock(return_value=code))
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=fake):
            await self.install()
            await self.install()
            fake._complete.assert_not_awaited()
        row = inventory(self.root)["demo"]
        from fat_fish_management.plugin_source_adapter import compile_route
        compile_route(row["route_code"], [("report_", ".png")])
        target = self.manager.plugin_store_path / "demo"
        module = ModuleType("data.plugins.demo.main")
        module.__file__ = str(target / "main.py")
        module.os = os
        with patch.dict(sys.modules, {module.__name__: module}):
            overlay.aliases(self.root, "demo", module)
            overlay.aliases(self.root, "demo", module)
            output = module.os.path.join(target, "report_42.png")
            self.assertEqual(Path(output), self.root / "data/plugin_data/demo/report_42.png")
            for name in ("report_logo.png", "report_../file.png", "report_x.txt", "other.png"):
                self.assertEqual(module.os.path.join(target, name), os.path.join(target, name))
        self.assertEqual(fingerprint(target), row["files"])

    async def test_new_tool_defaults_global_but_never_reopens_on_update_or_explicit_off(self):
        from fat_fish_management import plugin_review as review
        self.code.write_text("@llm_tool(name='forecast')\ndef forecast(): pass")
        await self.install()
        item, = review.reviews(self.root)
        self.assertEqual(item["tool_scope"], "global")
        review.action(self.root, "plugin-tools-on", "demo", item["sha256"])
        await self.install()
        self.assertEqual(review.reviews(self.root)[0]["tool_scope"], "owner")
        review.action(self.root, "plugin-tools-off", "demo", item["sha256"])
        await self.install()
        self.assertEqual(review.reviews(self.root)[0]["tool_scope"], "off")
        self.code.write_text(self.code.read_text() + "\nversion = 2")
        await self.install()
        self.assertEqual(review.reviews(self.root)[0]["tool_scope"], "off")

    async def test_initial_live_catalog_is_bound_once_and_only_to_verified_tools(self):
        star_map = {}
        from fat_fish_management import plugin_review as review
        from fat_fish_management.plugin_resume import _publish_tools

        module = "data.plugins.demo.main"
        def tool(name, source):
            def handler():
                pass
            handler.__module__ = source
            return SimpleNamespace(handler_module_path=module, name=name, handler=handler,
                                   is_background_task=False)

        tools = [tool("forecast", module), tool("foreign", "data.plugins.other.main"),
                 tool("ffa_internal", module)]
        self.manager.context.get_llm_tool_manager = lambda: SimpleNamespace(func_list=tools)
        star_map[module] = SimpleNamespace(name="demo", activated=True)
        with patch.dict("sys.modules", {"astrbot.core.star.star_handler": SimpleNamespace(star_map=star_map)}):
            await self.install()
        item, = review.reviews(self.root)
        self.assertEqual(item["tool_scope"], "global")
        self.assertEqual(item["tools"], ["forecast"])
        self.assertEqual(review._granted(self.root)["demo"]["catalog"], item["tool_sha256"])
        _publish_tools(self.root, {"demo": ["forecast", "other"]})
        self.assertEqual(review.reviews(self.root)[0]["tool_scope"], "off")

    async def test_same_package_keeps_owner_tools_until_content_changes(self):
        from fat_fish_management import plugin_review
        await self.install()
        digest = market.inventory(self.root)["demo"]["sha256"]
        market.atomic_json(plugin_review._tools_file(self.root), {"demo": digest})
        await self.install()
        self.assertEqual(plugin_review._granted(self.root), {"demo": digest})
        self.code.write_text("version = 2")
        await self.install()
        self.assertEqual(plugin_review._granted(self.root), {})

    async def test_global_grant_survives_identical_reinstall_only(self):
        from fat_fish_management import plugin_review
        await self.install()
        digest = market.inventory(self.root)["demo"]["sha256"]
        entries = {"demo": {"scope": "global", "sha256": digest}}
        market.atomic_json(plugin_review._tools_file(self.root), entries)
        await self.install()
        self.assertEqual(plugin_review._granted(self.root), entries)
        self.code.write_text("version = 3")
        await self.install()
        self.assertEqual(plugin_review._granted(self.root), {})

    async def test_update_restart_uninstall_reinstall(self):
        await self.install()
        self.manager.config.write_text("user")
        self.code.write_text("version = 2")
        self.assertEqual((await self.install())["name"], "demo")
        verify_plugins(self.root, self.release)
        new = self.root / "upgrade"
        new.mkdir()
        copy_plugin_resources(self.manager.plugin_store_path, new, self.release, self.root)
        self.assertEqual((new / "demo/main.py").read_text(), "version = 2")
        await simulate_native(self.manager, expected="demo", remove=True)
        self.assertEqual(market.inventory(self.root), {})
        self.assertFalse((self.manager.plugin_store_path / "demo").exists())
        await self.install()
        self.assertEqual(self.manager.config.read_text(), "user")

    async def test_selective_uninstall_and_reinstall(self):
        for config, data in ((True, False), (False, True), (True, True)):
            with self.subTest(config=config, data=data):
                await self.install()
                self.manager.config.write_text("user")
                self.manager.values["author/demo"]["key"] = "saved"
                for folder in ("plugin_data", "plugins_data"):
                    for plugin in ("demo", "other"):
                        path = self.root / "data" / folder / plugin
                        path.mkdir(parents=True, exist_ok=True)
                        (path / "file").write_text("saved")
                await simulate_native(self.manager, expected="demo", remove=True, delete_config=config, delete_data=data)
                await self.install()
                self.assertEqual(self.manager.config.exists(), not config)
                self.assertEqual(bool(self.manager.values["author/demo"]), not data)
                self.assertTrue(self.manager.values["author/other"])
                for folder in ("plugin_data", "plugins_data"):
                    self.assertEqual((self.root / "data" / folder / "demo/file").exists(), not data)
                    self.assertTrue((self.root / "data" / folder / "other/file").exists())

    async def test_only_config_and_no_data(self):
        await self.install()
        self.manager.config.write_text("user")
        self.manager.values["author/demo"].clear()
        await simulate_native(self.manager, expected="demo", remove=True, delete_config=True, delete_data=True)
        await self.install()
        self.assertFalse(self.manager.config.exists())

    async def test_uninstall_rejects_links_or_non_boolean_before_termination(self):
        await self.install()
        for flag in ("false", 1, None):
            with self.assertRaises(ValueError):
                await simulate_native(self.manager, expected="demo", remove=True, delete_data=flag)
        other = self.root / "data/config/other_config.json"
        other.write_text("private")
        self.manager.config.hardlink_to(other)
        with self.assertRaises(ValueError):
            await simulate_native(self.manager, expected="demo", remove=True, delete_config=True)
        self.assertIsNotNone(self.manager.plugin)
        self.assertEqual(other.read_text(), "private")

    async def test_offline_recovery_restores_plugin_preferences_after_interruption(self):
        import sqlite3
        from contextlib import closing
        from fat_fish_management.plugin_removal import Removal
        await self.install()
        change = market.prepare(self.root, "demo", None, native=True, delete_data=True)
        removal = Removal(self.root, self.manager, "demo", False, True)
        removal.backup = self.root / (".plugin-history-" + change["token"])
        await removal.cleanup(self.manager, root_dir_name="demo", plugin_label="demo",
                              plugin_id="author/demo", delete_config=False, delete_data=True)
        with closing(sqlite3.connect(self.root / "data/data_v4.db")) as db:
            db.execute("CREATE TABLE preferences (scope,scope_id,key,value,created_at,updated_at,"
                       "UNIQUE(scope,scope_id,key))")
            market.recover(self.root)
            self.assertEqual(db.execute("SELECT scope,scope_id,key,value FROM preferences").fetchall(),
                             [("plugin", "author/demo", "key", json.dumps({"val": "saved"}))])
            self.assertFalse((removal.backup / "preferences.json").exists())

    async def test_partial_native_cleanup_failure_restores_data_and_preferences(self):
        await self.install()
        target = self.root / "data/plugin_data/demo"
        target.mkdir(parents=True)
        (target / "file").write_text("original")
        self.manager.config.write_text("user")
        original = self.manager._cleanup_plugin_optional_artifacts

        async def partial(**options):
            await original(**options)
            self.manager.config.write_text("not deleted")

        with patch.object(self.manager, "_cleanup_plugin_optional_artifacts", partial), self.assertRaises(ValueError):
            await simulate_native(self.manager, expected="demo", remove=True, delete_data=True, delete_config=True)
        self.assertEqual(self.manager.config.read_text(), "user")
        self.assertEqual((target / "file").read_text(), "original")
        self.assertEqual(self.manager.values["author/demo"], {"key": "saved"})
        self.assertIsNotNone(self.manager.plugin)

    async def test_failure_restores_config_and_code(self):
        await self.install()
        self.manager.config.write_text("user")
        before = market.inventory(self.root)
        self.code.write_text("changed = True")
        self.manager.fail = True
        with self.assertRaisesRegex(ValueError, "load failed"):
            await self.install()
        self.assertEqual(market.inventory(self.root), before)
        self.assertEqual(self.manager.config.read_text(), "user")
        verify_plugins(self.root, self.release)
        self.assertIsNotNone(self.manager.plugin)

    async def test_interrupt_and_lock(self):
        await self.install()
        with market.exclusive(self.root, ".plugin-lock"), self.assertRaises(RuntimeError):
            await self.install()
        market.prepare(self.root, "demo", None)
        with self.assertRaisesRegex(ValueError, "recover-plugin"):
            verify_plugins(self.root, self.release)
        market.recover(self.root)
        verify_plugins(self.root, self.release)

    async def test_tampering_and_quarantine(self):
        await self.install()
        (self.manager.plugin_store_path / "demo/main.py").write_text("bad")
        with self.assertRaises(ValueError):
            verify_plugins(self.root, self.release)
        market.quarantine(self.root, "demo")
        verify_plugins(self.root, self.release)

    async def test_source_switch_does_not_unload(self):
        await self.install()
        before = self.manager.plugin
        with self.assertRaises(ValueError):
            await simulate_native(self.manager, staged=self.package, source="https://example.org/other")
        self.assertIs(before, self.manager.plugin)

    async def test_first_load_failure(self):
        self.manager.fail = True
        with self.assertRaisesRegex(ValueError, "load failed"):
            await self.install()
        self.assertFalse(self.manager.config.exists())
        verify_plugins(self.root, self.release)
        self.assertEqual(market.inventory(self.root), {})


    async def test_dashboard_reports_unverified_process_risk_without_disclosing_source(self):
        import sys
        from unittest.mock import AsyncMock
        from fat_fish_management.plugin_review import reviews

        class PluginServiceError(Exception):
            def __init__(self, reason, public_message):
                self.public_message = public_message

        native = AsyncMock()
        install = market.installation(native)
        module = SimpleNamespace(PluginServiceError=PluginServiceError)
        with patch.dict(sys.modules, {"astrbot.dashboard.services.plugin_service": module}):
            folder = self.package / "webui"
            folder.mkdir()
            source = folder / "server.py"
            source.write_text("\n" * 59 + "subprocess.run(['taskkill', secret_token])")
            with self.assertRaises(PluginServiceError) as error:
                await install(self.manager, self.package, ignore_version_check=True)
            notice = error.exception.public_message
            self.assertIn("结束系统进程", notice)
            self.assertNotIn("建议不要安装", notice)
            self.assertIn("市场插件审核", notice)
            self.assertNotIn("secret_token", notice)
            self.assertNotIn(str(self.root), notice)
            high, = reviews(self.root)
            self.assertTrue(high["risk_override"])
            self.assertFalse(high["high_risk"])
            self.assertEqual(high["status"], "pending")
            source.write_text("asyncio.create_task(job())")
            with self.assertRaises(PluginServiceError) as error:
                await install(self.manager, self.package)
            pending, = reviews(self.root)
            self.assertEqual(pending["status"], "pending")
            self.assertNotIn(pending["sha256"][:12], error.exception.public_message)
            self.assertIn("市场插件审核", error.exception.public_message)
            self.assertNotIn("异步任务", error.exception.public_message)
            self.assertNotIn("不能通过", error.exception.public_message)
            native.assert_not_awaited()
            self.assertFalse(market.inventory(self.root))
            self.assertFalse((self.root / "private/plugin-journal.json").exists())
            with patch.object(market, "inspect_package", side_effect=ValueError("private error")):
                with self.assertRaisesRegex(ValueError, "private error"):
                    await install(self.manager, self.package)

    def test_preflight_notice_redacts_untrusted_labels(self):
        for path in ("../secret/key.py", "C:/keys.py", "web/<b>unsafe.py", "web/\nlabel.py", "z" * 121):
            error = market.BlockedOperation(path, 42, operation="untrusted_expression")
            self.assertIn("插件源码:42", error.public_message)
            self.assertNotIn(path, error.public_message)
            self.assertNotIn("untrusted_expression", error.public_message)

    async def test_uninstalled_review_does_not_prompt_again(self):
        self.code.write_text("asyncio.create_task(job())")
        with self.assertRaisesRegex(ValueError, "plugin-approve"):
            await self.install()
        self.assertIsNotNone(market.plugin_overlay.review_summary(self.root))
        market.plugin_overlay.forget(self.root, "demo")
        self.assertIsNone(market.plugin_overlay.review_summary(self.root))

    async def test_review_and_revocation(self):
        self.code.write_text("asyncio.create_task(job())")
        row = market.inspect_offline(self.root, self.package)
        self.assertEqual(row["review"][0]["capability"], "create_task")
        with self.assertRaisesRegex(ValueError, "plugin-approve"):
            await self.install()
        with self.assertRaises(ValueError):
            market.plugin_overlay.approve(self.root, row, "0"*64)
        summary = market.plugin_overlay.review_summary(self.root)
        self.assertEqual(summary, {"plugin": "demo", "sha256": row["sha256"], "checks": ["create_task"], "aliases": 0})
        market.plugin_overlay.approve(self.root, row, row["sha256"])
        self.assertIsNone(market.plugin_overlay.review_summary(self.root))
        await self.install()
        self.code.write_text("asyncio.create_task(other())")
        with self.assertRaisesRegex(ValueError, "plugin-approve"):
            await self.install()
        market.revoke(self.root, "demo")
        with self.assertRaises(ValueError):
            market.plugin_overlay.require_review(self.root, row)
        self.assertFalse(market.inventory(self.root))

    async def test_alias_proposal_has_closed_schema(self):
        self.code.write_text("@filter.command('hello')\ndef f(): pass")
        row = market.inspect_package(self.package, reserved=market.CommandSnapshot({"hello"}))
        overlay = market.plugin_overlay
        proposal = overlay.draft(self.root, row)
        from fat_fish_management import plugin_review
        plugin_review.remember(self.root, row)
        with self.assertRaises(overlay.UnavailablePlan):
            overlay.approve(self.root, row, row["sha256"])
        market.atomic_json(plugin_review._path(self.root, row["name"]), {
            "proposal": proposal, "analysis": "",
            "adapter_plan": {"decision": "adapt", "patches": ["command_alias"]}})
        evidence = dict(proposal=proposal, reproduced=True, native_settings_insufficient=True,
                        isolated_pass=True, combined_pass=True, permissions_unchanged=True)
        with self.assertRaises(ValueError):
            overlay.approve(self.root, row, row["sha256"], {**evidence, "admin": True})
        overlay.approve(self.root, row, row["sha256"], evidence)
        command = SimpleNamespace(command_name="hello", alias={"hello"}, _cmpl_cmd_names=["hello"])
        overlay.apply_aliases(SimpleNamespace(event_filters=[command]), row["aliases"], SimpleNamespace)
        self.assertEqual(command.command_name, "hello1")
        self.assertFalse(command.alias)
        (self.release / "payload-manifest.json").write_text("[ ]")
        with self.assertRaises(ValueError):
            overlay.require_review(self.root, row)

    async def test_changed_registration_fails(self):
        original = self.manager.load

        async def mismatch(specified_dir_name):
            result = await original(specified_dir_name)
            self.manager.plugin.name = "unexpected"
            return result

        self.manager.load = mismatch
        with self.assertRaisesRegex(ValueError, "注册失败"):
            await self.install()
        self.assertFalse(market.inventory(self.root))

    async def test_disabled_update_stays_inactive(self):
        await self.install()
        self.manager.plugin.activated = False
        original = self.manager.load

        async def disabled(specified_dir_name):
            result = await original(specified_dir_name)
            self.manager.plugin.activated = False
            return result

        self.manager.load = disabled
        await self.install()
        self.assertFalse(self.manager.plugin.activated)

    async def test_offline_rollback_retains_current_settings(self):
        await self.install()
        self.code.write_text("new = True")
        await self.install()
        self.manager.config.write_text("new settings")
        market.rollback(self.root, "demo")
        self.assertEqual(self.manager.config.read_text(), "new settings")
        self.assertEqual((self.manager.plugin_store_path / "demo/main.py").read_text(), "pass")
        verify_plugins(self.root, self.release)


class WebHandlerLifecycle(unittest.TestCase):
    def test_only_exact_plugin_namespace_is_removed(self):
        def route(module):
            return ("/demo", SimpleNamespace(__module__=module), ["GET"], "")
        keep = [route("data.plugins.demo_extra.main"), route("astrbot.builtin_stars.demo")]
        routes = keep + [route("data.plugins.demo"), route("data.plugins.demo.api")]
        ctx = SimpleNamespace(registered_web_apis=routes)
        for invalid in (None, "data.plugins", "astrbot.builtin_stars.demo"):
            market.remove_web_handlers(ctx, invalid)
            self.assertEqual(len(routes), 4)
        for _ in range(2):
            market.remove_web_handlers(ctx, "data.plugins.demo.main")
            self.assertIs(ctx.registered_web_apis, routes)
            self.assertEqual(routes, keep)
