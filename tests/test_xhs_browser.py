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
    async def test_owner_share_schedules_llm_prefetch_without_short_circuiting(self):
        link = "https://xhslink.com/o/Ab3"
        extras = {}
        event = Mock()
        event.get_extra.side_effect = lambda key, default=None: extras.get(key, default)
        event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
        remembered = []
        gateway = SimpleNamespace(
            xhs=SimpleNamespace(browser=object(), enabled=lambda: True),
            _send_command_receipt=AsyncMock(),
            _remember_xhs_source=lambda msg, p, u: remembered.append(u),
        )
        message = SimpleNamespace(text="看看正文和评论 " + link)
        admission = SimpleNamespace(role=Role.OWNER, principal_id="owner-1")
        result = await prepare_chat(gateway, event, message, None, SimpleNamespace(provider=None),
                                    admission, None, lambda: True, None, None, private=True)
        self.assertIsNotNone(result)
        self.assertEqual(result.words, ["看看正文和评论", link])
        self.assertEqual(extras.get("_ffa_xhs_card_prefetch"), (None, message, admission, ("/xhs", "shared", link)))
        self.assertEqual(remembered, [link])
        event.stop_event.assert_not_called()
        gateway._send_command_receipt.assert_not_awaited()

    async def test_owner_share_extracts_card_link_from_merged_turn(self):
        link = "https://xhslink.com/o/Ab3"
        extras = {}
        event = Mock()
        event.get_extra.side_effect = lambda key, default=None: extras.get(key, default)
        event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
        prior_native = Mock()
        prior_native.get_extra.side_effect = lambda key, default=None: link if key == "_ffa_qq_xhs_card_link" else default
        turn = SimpleNamespace(items=(SimpleNamespace(native=prior_native), SimpleNamespace(native=event)))
        gateway = SimpleNamespace(xhs=SimpleNamespace(browser=object(), enabled=lambda: True),
                                  _send_command_receipt=AsyncMock())
        message = SimpleNamespace(text="这咋说的")
        admission = SimpleNamespace(role=Role.OWNER, principal_id="owner-1")
        result = await prepare_chat(gateway, event, message, None, SimpleNamespace(provider=None),
                                    admission, None, lambda: True, None, turn, private=True)
        self.assertIsNotNone(result)
        self.assertEqual(extras.get("_ffa_xhs_card_prefetch"), (None, message, admission, ("/xhs", "shared", link)))

    async def test_owner_followup_uses_recent_xhs_source_for_image_and_comments(self):
        link = "https://www.xiaohongshu.com/explore/" + "a" * 24
        gateway = SimpleNamespace(
            xhs=SimpleNamespace(browser=object(), enabled=lambda: True),
            _send_command_receipt=AsyncMock(),
            _recent_xhs_source=lambda msg, p: link,
        )
        admission = SimpleNamespace(role=Role.OWNER, principal_id="owner-1")
        for text, expected in (
            ("第2张图写了啥", ("/xhs", "image", link, "2")),
            ("多看看评论区还有啥", ("/xhs", "comments", link, "3")),
        ):
            extras = {}
            event = Mock()
            event.get_extra.side_effect = lambda key, default=None: extras.get(key, default)
            event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
            message = SimpleNamespace(text=text)
            result = await prepare_chat(gateway, event, message, None, SimpleNamespace(provider=None),
                                        admission, None, lambda: True, None, None, private=True)
            self.assertIsNotNone(result)
            self.assertEqual(extras.get("_ffa_xhs_card_prefetch"), (None, message, admission, expected))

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

    async def test_public_evidence_third_party_fallback_and_own_note_fail_closed(self):
        from fat_fish.external_platform.xhs_notes import Target

        browser, _, driver = self.prepare()
        browser.driver = driver
        browser.driver.chromium.launch = AsyncMock(side_effect=RuntimeError("anon 404"))
        target = Target("c" * 24)
        third_party = {
            "note_id": "c" * 24,
            "user": {"user_id": "b" * 24},
            "public_verified": False,
            "image_list": [
                {"url_default": "https://sns-webpic-qc.xhscdn.com/pic1.jpg", "width": 100, "height": 100},
                {"url_default": "https://untrusted.example/pic2.jpg", "width": 100, "height": 100},
            ],
        }
        await browser._public_evidence(third_party, target, AsyncMock(return_value=True), bot_account="a" * 24)
        self.assertTrue(third_party["public_verified"])
        self.assertEqual(len(third_party["public_images"]), 1)
        self.assertIn("xhscdn.com", third_party["public_images"][0]["url_default"])

        own_note = {
            "note_id": "d" * 24,
            "user": {"user_id": "a" * 24},
            "public_verified": False,
            "image_list": [{"url_default": "https://sns-webpic-qc.xhscdn.com/own.jpg", "width": 100, "height": 100}],
        }
        await browser._public_evidence(own_note, Target("d" * 24), AsyncMock(return_value=True), bot_account="a" * 24)
        self.assertFalse(own_note["public_verified"])
        self.assertNotIn("public_images", own_note)
