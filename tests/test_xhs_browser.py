import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.core.identity import Role
from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.external_platform.xhs_browser import BrowserRuntime
from fat_fish.gateway.chat_preparation import prepare_chat
from fat_fish.external_platform.xhs_notes import shared_note


class SharedNoteTests(unittest.TestCase):
    def test_shared_note_accepts_one_official_target(self):
        url = "https://xhslink.com/o/Ab3"
        self.assertEqual(shared_note(f"看一下 {url} 【小红书】"), url)
        self.assertIsNone(shared_note(url + " https://xhslink.com/o/Cd4"))
        self.assertIsNone(shared_note("https://xhslink.com.evil.test/o/Ab3"))
        self.assertIsNone(shared_note("https://www.xiaohongshu.com/login"))


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_share_prepares_chat_evidence_without_short_circuiting(self):
        link = "https://xhslink.com/o/Ab3"
        extras = {}
        event = Mock()
        event.get_extra.side_effect = lambda key, default=None: extras.get(key, default)
        event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
        gateway = SimpleNamespace(xhs=SimpleNamespace(browser=object(), enabled=lambda: True),
                                  _send_command_receipt=AsyncMock())
        message = SimpleNamespace(text="看看正文和评论 " + link)
        admission = SimpleNamespace(role=Role.OWNER)
        with patch("fat_fish.gateway.xhs_commands.xhs_command", new=AsyncMock(return_value="正文与评论")) as handler, \
             patch("fat_fish.integrations.web_chat.start_web_progress") as start_progress:
            result = await prepare_chat(gateway, event, message, None, SimpleNamespace(provider=None),
                                        admission, None, lambda: True, None, None, private=True)
        self.assertIsNotNone(result)
        self.assertEqual(result.words, ["看看正文和评论", link])
        self.assertEqual(handler.await_args.args[4], ("/xhs", "shared", link))
        self.assertEqual(extras.get("_ffa_xhs_chat_evidence"), "正文与评论")
        self.assertTrue(extras.get("_ffa_search_blocked"))
        start_progress.assert_called_once_with(
            event, activity="xhs", system_message="正在读取小红书笔记，完成后会发送结果。",
        )
        event.stop_event.assert_not_called()
        gateway._send_command_receipt.assert_not_awaited()

    async def test_owner_share_stops_if_permission_revoked_during_read(self):
        link = "https://xhslink.com/o/Ab3"
        event = Mock()
        event.get_extra.return_value = None
        gateway = SimpleNamespace(xhs=SimpleNamespace(browser=object(), enabled=lambda: True),
                                  _send_command_receipt=AsyncMock())
        message = SimpleNamespace(text=link)
        admission = SimpleNamespace(role=Role.OWNER)
        with patch("fat_fish.gateway.xhs_commands.xhs_command", new=AsyncMock(return_value="正文与评论")), \
             patch("fat_fish.integrations.web_chat.start_web_progress") as start_progress, \
             patch("fat_fish.integrations.web_chat.finish_web_progress", new=AsyncMock()) as finish_progress:
            result = await prepare_chat(gateway, event, message, None, SimpleNamespace(provider=None),
                                        admission, None, lambda: False, None, None, private=True)
        self.assertIsNone(result)
        start_progress.assert_called_once()
        finish_progress.assert_awaited_once_with(event)
        event.stop_event.assert_called_once()
        gateway._send_command_receipt.assert_not_awaited()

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
