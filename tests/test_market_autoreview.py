import asyncio
import unittest
from unittest.mock import patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_overlay, plugin_review, plugin_transaction as market


class AutoReview(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = f = fixtures.Market()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.manager._pm_lock = asyncio.Lock()
        f.code.write_text("asyncio.create_task(job())")

    async def test_capabilities_are_notice_only_without_model_dependency(self):
        self.f.code.write_text("self.context.send_message(target, msg)\nasyncio.create_task(job())")
        with patch.object(plugin_review, "analyze_decision", side_effect=asyncio.TimeoutError()) as analyze:
            receipt = {}
            await fixtures.simulate_native(self.f.manager, staged=self.f.package, receipt=receipt)
            await self.f.install()
            analyze.assert_not_awaited()
        row, = plugin_review.reviews(self.f.root)
        self.assertEqual((row["status"], row["review_level"]), ("installed", "notice"))
        self.assertEqual(row["capabilities"], ["create_task", "send_message"])
        self.assertIn("发送消息", receipt["ffa_notice"])
        self.assertNotIn("send_message", receipt["ffa_notice"])
        self.assertFalse((self.f.root / "private/market-staged").exists())

    async def test_complex_change_requires_consent_even_when_analysis_times_out(self):
        from test_plugin_service_adapter import SOURCE
        self.f.code.write_text(SOURCE)
        with patch("fat_fish_management.plugin_autoreview._select_patch", return_value={
                "decision":"adapt", "patches":["service_guard"], "summary":"仅本机"}), \
             patch.object(plugin_review, "analyze_decision", side_effect=asyncio.TimeoutError()):
            with self.assertRaises(plugin_overlay.PendingReview):
                await self.f.install()
        row, = plugin_review.reviews(self.f.root)
        self.assertEqual((row["status"], row["review_level"]), ("pending", "confirm"))
        self.assertTrue((self.f.root / "private/market-staged" / row["sha256"] / "package/main.py").exists())

    async def test_direct_and_invalid_platform_declaration_skip_dsh(self):
        with patch.object(plugin_review, "analyze_decision") as analyze:
            self.f.code.write_text("from astrbot.api.platform import register_platform_adapter")
            with self.assertRaises(market.BlockedOperation):
                await self.f.install()
            self.f.code.write_text("pass")
            await self.f.install()
            analyze.assert_not_awaited()

    async def test_stale_help_is_only_a_local_notice(self):
        from fat_fish_management.plugin_features import alias_help_warnings
        self.f.code.write_text(
            "@filter.command('hello')\nasync def f(event):\n"
            "    if event.message_str == '/hello':\n"
            "        yield event.plain_result('/hello1 /hello-extra https://example.com/hello')\n"
            "    logger.info('/hello')\n"
        )
        from fat_fish_management.plugin_compatibility import inspect_package
        row = inspect_package(self.f.package)
        row["aliases"] = {"hello": "hello1"}
        self.assertEqual(alias_help_warnings(self.f.package, row), [])
        self.f.code.write_text(self.f.code.read_text() + "    yield event.plain_result(f'Help /hello {1}')\n")
        self.assertEqual(alias_help_warnings(self.f.package, row), [])  # stale digest
        receipt = {}
        with patch.object(market, "_reserved_names", return_value=market.CommandSnapshot({"hello"})), \
             patch.object(plugin_review, "analyze_decision") as analyze:
            await fixtures.simulate_native(self.f.manager, staged=self.f.package, receipt=receipt)
            analyze.assert_not_awaited()
        item, = plugin_review.reviews(self.f.root)
        self.assertEqual(item["status"], "installed")
        self.assertIn("可能仍写着 /hello", item["warnings"][0])
        self.assertIn("/hello1", item["warnings"][0])
        self.assertIn(item["warnings"][0], receipt["ffa_notice"])

    async def test_numbered_command_uses_local_plan_and_preserves_other_checks(self):
        self.f.code.write_text("@filter.command('hello')\ndef f(): pass")
        with patch.object(market, "_reserved_names", return_value=market.CommandSnapshot({"hello"})), \
             patch("fat_fish_management.plugin_autoreview._select_patch") as plan, \
             patch.object(plugin_review, "analyze_decision") as analyze:
            await self.f.install()
            self.assertEqual(market.inventory(self.f.root)["demo"]["aliases"], {"hello": "hello1"})
            analyze.assert_not_awaited()
            self.f.code.write_text(self.f.code.read_text() + "\nasyncio.create_task(job())")
            receipt = {}
            await fixtures.simulate_native(self.f.manager, staged=self.f.package, receipt=receipt)
            self.assertIn("/hello1", receipt["ffa_notice"])
            self.assertIn("后台", receipt["ffa_notice"])
            analyze.assert_not_awaited()
            plan.assert_not_awaited()

    async def test_service_requires_verified_plan_and_consent(self):
        from test_plugin_service_adapter import SOURCE
        self.f.code.write_text(SOURCE)
        with patch("fat_fish_management.plugin_autoreview._select_patch", return_value=None):
            with self.assertRaises(plugin_overlay.UnavailablePlan):
                await self.f.install()
        with patch("fat_fish_management.plugin_autoreview._select_patch", return_value={
                "decision": "adapt", "patches": ["service_guard"], "summary": "仅本机可用"}), \
             patch.object(plugin_review, "analyze_decision", return_value={"decision":"allow", "summary":"仅本机"}):
            with self.assertRaises(plugin_overlay.PendingReview):
                await self.f.install()
            row, = plugin_review.reviews(self.f.root)
            self.assertTrue(row["can_approve"])
            self.assertIn("端口", row["adaptations"][0])
            self.assertFalse(market.inventory(self.f.root))

    async def test_persona_capability_alone_is_a_warning(self):
        self.f.code.write_text("self.persona_manager.update_persona(user, profile)")
        receipt = {}
        await fixtures.simulate_native(self.f.manager, staged=self.f.package, receipt=receipt)
        item, = plugin_review.reviews(self.f.root)
        self.assertEqual(item["review_level"], "notice")
        self.assertIn("人格", receipt["ffa_notice"])

    async def test_stored_task_cancelled_at_shutdown_is_local(self):
        source = """
class Extension:
    async def initialize(self):
        self.job = asyncio.create_task(self.refresh())
    async def refresh(self):
        await self.persist()
    async def terminate(self):
        if self.job:
            self.job.cancel()
"""
        with patch.object(plugin_review, "analyze_decision") as analyze:
            self.f.code.write_text(source)
            await self.f.install()
            analyze.assert_not_awaited()
        for replacement in ("self.other.cancel()", "return", "self.job = None"):
            self.f.code.write_text(source.replace("self.job.cancel()", replacement))
            self.assertEqual(market.inspect_package(self.f.package)["review"][0]["capability"], "create_task")
        self.f.code.write_text(source.replace("self.persist()", "self.context.send_message(target, message)"))
        self.assertEqual(market.inspect_package(self.f.package)["review"][0]["capability"], "send_message")
