import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.gateway.bili_search_intent import wants_next_bili_page


class BiliSearchIntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_passes_only_the_current_utterance_and_verified_quote_flag(self):
        phrases = ("都不是我想看的 看下一页", "这批都翻完了，再给我看看后面搜到的")
        fn = AsyncMock(return_value=SimpleNamespace(completion_text="next"))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=fn)))
        for phrase in phrases:
            self.assertTrue(await wants_next_bili_page(context, "qq:private", phrase, quoted=True))
            args = fn.await_args.kwargs
            self.assertEqual(json.loads(args["prompt"]), {"已核验引用当前搜索结果": True, "当前用户消息": phrase})
            self.assertEqual(args["contexts"], [])
            self.assertIsNone(args["func_tool"])

    async def test_rejects_unavailable_provider_links_and_unsolicited_output(self):
        fn = AsyncMock(return_value=SimpleNamespace(completion_text="next: publish"))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=fn)))
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "后面的呢？"))
        fn.return_value = SimpleNamespace(completion_text="other")
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "漫画的下一页"))
        fn.reset_mock()
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "翻到 https://example.invalid"))
        fn.assert_not_awaited()
        context.get_using_provider_async.side_effect = OSError
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "再找一页"))
