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
                "decision": "allow", "summary": "后台刷新"}) as analyze:
            await self.f.install()
            await self.f.install()
            analyze.assert_awaited_once()
        row, = plugin_review.reviews(self.f.root)
        self.assertEqual(row["status"], "installed")
        self.assertIn("自动审核通过", row["analysis"])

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
