import asyncio
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock

from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.external_platform.xhs_browser import BrowserRuntime


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    def prepare(self):
        browser = BrowserRuntime(Path("unused"), "unused", idle=0.01)
        ctx, driver = AsyncMock(), AsyncMock()
        async def launch():
            if not browser.context:
                browser.context, browser.driver = ctx, driver
                browser.page = AsyncMock()
                browser.page.evaluate.return_value = "a" * 24
                browser.page.locator = Mock(return_value=AsyncMock(**{"count.return_value": 0}))
                browser.page.get_by_text = Mock(return_value=AsyncMock(**{"count.return_value": 0}))
                browser.page.url = "https://www.xiaohongshu.com/explore"
        browser._open = AsyncMock(side_effect=launch)
        self.addAsyncCleanup(browser.stop)
        return browser, ctx, driver

    async def test_idle_reclaims_and_next_request_reopens(self):
        browser, ctx, driver = self.prepare()
        owner = AsyncMock(return_value=True)
        self.assertEqual(await browser.run(owner, expected="a"*24), "a"*24)
        await asyncio.wait_for(self.wait_closed(browser), 1)
        ctx.close.assert_awaited_once()
        driver.stop.assert_awaited_once()
        self.assertEqual(await browser.run(owner, expected="a"*24), "a"*24)
        self.assertEqual(browser._open.await_count, 2)

    async def wait_closed(self, browser):
        while browser.context is not None:
            await asyncio.sleep(0.01)

    async def test_wrong_account_closed_and_revoked_owner_never_starts(self):
        browser, ctx, _ = self.prepare()
        with self.assertRaises(Unavailable):
            await browser.run(AsyncMock(return_value=True), expected="b"*24)
        ctx.close.assert_awaited_once()
        with self.assertRaises(PermissionError):
            await browser.run(AsyncMock(return_value=False), expected="a"*24)
        browser._open.assert_awaited_once()
