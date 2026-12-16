"""Desktop approval handoff to the running native install transaction."""
import asyncio
import shutil
import unittest

from fat_fish_management import plugin_resume as resume, plugin_review as review
from fat_fish_management import plugin_transaction as market
import test_market_transaction as fixtures


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        fixture.code.write_text("asyncio.create_task(job())")
        self.source = "https://example.org/repo"
        self.row = market.inspect_package(fixture.package, self.source)
        self.digest = self.row["sha256"]
        review.remember(self.root, self.row)
        self.proposal = review._request(self.root, "demo", self.digest)["proposal"]
        self.folder = self.root / "private/market-staged" / self.digest
        from fat_fish_management.plugin_autoreview import cache
        cache(self.root, fixture.package, self.proposal, self.source, None)
        self.metadata = self.folder / "source.json"
        self.manager = fixture.manager
        self.manager._pm_lock = asyncio.Lock()

        @market.installation
        async def install(manager, path, ignore_version_check=False):
            self.assertTrue(manager._pm_lock.locked())
            self.assertFalse(ignore_version_check)
            target = manager.plugin_store_path / "demo"
            shutil.move(path, target)
            self.assertTrue((await manager.load("demo"))[0])

        self.manager._install_plugin_from_directory = install.__get__(self.manager)

    def queue(self):
        market.plugin_overlay.approve(self.root, self.row, self.digest)
        return resume.enqueue(self.root, self.proposal)

    async def test_live_approval_reuses_native_install_and_unlocks(self):
        worker = resume.start(self.manager)
        self.assertIs(resume.start(self.manager), worker)
        try:
            status = await asyncio.to_thread(review.action, self.root, "plugin-approve", "demo", self.digest)
            self.assertIn("已批准并安装", status["message"])
            self.assertFalse(self.manager._pm_lock.locked())
            self.assertFalse(self.folder.exists())
            self.assertEqual(market.inventory(self.root)["demo"]["source"], self.source)
            self.assertFalse((self.root / "private/plugin-owner-tools.json").exists())
            self.assertEqual(review.reviews(self.root)[0]["status"], "installed")
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def rejected(self, request):
        await resume.consume(self.manager)
        self.assertIn("未完成", resume.result(request, 0.1))
        self.assertFalse(market.inventory(self.root))
        self.assertIsNone(self.manager.plugin)

    async def test_same_installed_digest_can_resume_after_new_review(self):
        import json
        market.save(self.root, {"demo": self.row})
        request = json.loads(self.queue().read_bytes())
        self.assertEqual(resume._verify(self.root, request)[1], self.proposal)
        market.save(self.root, {})
        with self.assertRaises(ValueError):
            resume._verify(self.root, request)

    async def test_revoked_before_consume(self):
        request = self.queue()
        market.plugin_overlay.approval_path(self.root, self.row).unlink()
        await self.rejected(request)

    async def test_source_changed(self):
        request = self.queue()
        self.metadata.write_text(self.metadata.read_text().replace("example.org", "other.org"))
        await self.rejected(request)

    async def test_tamper_into_no_review_package_still_rejected(self):
        request = self.queue()
        (self.folder / "package/main.py").write_text("pass")
        await self.rejected(request)

    async def test_old_cache_and_timeout_do_not_report_install(self):
        self.assertIn("尚未收到", resume.result(self.queue(), 0))
        self.metadata.unlink()
        self.assertIn("重新安装", resume.result(resume.enqueue(self.root, self.proposal)))
