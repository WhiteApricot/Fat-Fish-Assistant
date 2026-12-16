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

    async def test_reviewed_once_then_native_install(self):
        with patch.object(plugin_review, "analyze_decision", return_value={
                "decision": "allow", "summary": "后台刷新", "suggestion": "检查停用后是否停止刷新"}) as analyze:
            await self.f.install()
            await self.f.install()
            analyze.assert_awaited_once()
        row, = plugin_review.reviews(self.f.root)
        self.assertEqual(row["status"], "installed")
        self.assertIn("自动审核通过", row["analysis"])
        self.assertEqual(row["suggestion"], "检查停用后是否停止刷新")
        self.assertEqual(row["capabilities"], ["create_task"])

    async def test_manual_and_timeout_cache_only(self):
        for result in ["manual", "deny", asyncio.TimeoutError()]:
            with patch.object(plugin_review, "analyze_decision") as analyze:
                if isinstance(result, str):
                    analyze.return_value = {"decision": result, "summary": "请核对"}
                else:
                    analyze.side_effect = result
                with self.assertRaises(plugin_overlay.PendingReview):
                    await self.f.install()
            row, = plugin_review.reviews(self.f.root)
            self.assertEqual(row["status"], "pending")
            self.assertFalse(market.inventory(self.f.root))
            folder = self.f.root / "private/market-staged" / row["sha256"]
            self.assertTrue((folder / "package/main.py").is_file())

    async def test_direct_and_blocked_skip_dsh(self):
        with patch.object(plugin_review, "analyze_decision") as analyze:
            self.f.code.write_text("asyncio.set_event_loop(loop)")
            with self.assertRaises(market.BlockedOperation):
                await self.f.install()
            self.f.code.write_text("pass")
            await self.f.install()
            analyze.assert_not_awaited()

    async def test_numbered_command_uses_local_plan_and_preserves_other_checks(self):
        self.f.code.write_text("@filter.command('hello')\ndef f(): pass")
        with patch.object(market, "_reserved_names", return_value=market.CommandSnapshot({"hello"})), \
             patch("fat_fish_management.plugin_autoreview._select_patch") as plan, \
             patch.object(plugin_review, "analyze_decision") as analyze:
            await self.f.install()
            self.assertEqual(market.inventory(self.f.root)["demo"]["aliases"], {"hello": "hello1"})
            analyze.assert_not_awaited()
            self.f.code.write_text(self.f.code.read_text() + "\nasyncio.create_task(job())")
            analyze.return_value = {"decision": "manual", "summary": "需要核对"}
            with self.assertRaises(plugin_overlay.PendingReview):
                await self.f.install()
            pending, = (r for r in plugin_review.reviews(self.f.root) if r["status"] == "pending")
            self.assertFalse(pending["requires_alias_verification"])
            self.assertTrue(pending["can_approve"])
            analyze.assert_awaited_once()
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

    async def test_persona_writes_require_human_even_if_model_allows(self):
        self.f.code.write_text("self.persona_manager.update_persona(user, profile)")
        with patch.object(plugin_review, "analyze_decision", return_value={"decision":"allow", "summary":"允许"}):
            with self.assertRaises(plugin_overlay.PendingReview):
                await self.f.install()
        item, = plugin_review.reviews(self.f.root)
        self.assertIn("persona_write", item["issues"][0])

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
