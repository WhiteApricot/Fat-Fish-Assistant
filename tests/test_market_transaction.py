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
        self.plugin = None
        self.failed_plugin_dict = {}
        self.fail = False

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
        if staged:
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
        with self.assertRaises(ValueError):
            await simulate_native(self.manager, expected="demo", remove=True, purge=True)
        await simulate_native(self.manager, expected="demo", remove=True)
        self.assertEqual(market.inventory(self.root), {})
        self.assertFalse((self.manager.plugin_store_path / "demo").exists())
        await self.install()
        self.assertEqual(self.manager.config.read_text(), "user")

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


    async def test_dashboard_distinguishes_non_approvable_operation_from_pending_review(self):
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
            source.write_text("\n" * 59 + "asyncio.set_event_loop(secret_token)")
            with self.assertRaises(PluginServiceError) as error:
                await install(self.manager, self.package, ignore_version_check=True)
            notice = error.exception.public_message
            self.assertIn("webui/server.py:60", notice)
            self.assertIn("set_event_loop", notice)
            self.assertIn("不能通过 DeepSeek Harness 批准", notice)
            self.assertNotIn("secret_token", notice)
            self.assertNotIn(str(self.root), notice)
            self.assertEqual(reviews(self.root), [])
            source.write_text("asyncio.create_task(job())")
            with self.assertRaises(PluginServiceError) as error:
                await install(self.manager, self.package)
            pending, = reviews(self.root)
            self.assertEqual(pending["status"], "pending")
            self.assertIn(pending["sha256"][:12], error.exception.public_message)
            self.assertIn("市场插件审核", error.exception.public_message)
            self.assertIn("异步任务", error.exception.public_message)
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
        row = market.inspect_package(self.package, installed={"another": {"routes": [], "commands": ["hello"]}})
        overlay = market.plugin_overlay
        proposal = overlay.draft(self.root, row)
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
