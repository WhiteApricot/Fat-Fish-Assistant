import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.gateway.bili_search_intent import (
    classify_new_bili_search, is_new_bili_search_candidate, wants_next_bili_page,
)


class BiliSearchIntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_passes_bounded_recent_chat_and_verified_search_context(self):
        phrases = ("都不是我想看的 看下一页", "这批都翻完了，再给我看看后面搜到的")
        fn = AsyncMock(return_value=SimpleNamespace(completion_text="next"))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=fn)))
        chat = tuple({"说话方": "主人", "文字": f"第{i}条"} for i in range(6))
        result = {"页码": 1, "候选数量": 3}
        for phrase in phrases:
            self.assertTrue(await wants_next_bili_page(context, "qq:private", phrase,
                                                       quoted=True, result=result, chat=chat))
            args = fn.await_args.kwargs
            self.assertEqual(json.loads(args["prompt"]), {
                "已送达搜索页": result, "已核验引用当前搜索结果": True,
                "搜索回执之后的同会话用户消息": list(chat[-4:]),
                "搜索回执之后的其他同会话程序回执": [], "当前用户消息": phrase,
            })
            self.assertEqual(args["contexts"], [])
            self.assertIsNone(args["func_tool"])

    async def test_rejects_unavailable_provider_links_and_unsolicited_output(self):
        fn = AsyncMock(return_value=SimpleNamespace(completion_text="next: publish"))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=fn)))
        result = {"页码": 1, "候选数量": 3}
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "后面的呢？", result=result))
        fn.return_value = SimpleNamespace(completion_text="other")
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "漫画的下一页", result=result))
        fn.reset_mock()
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "翻到 https://example.invalid", result=result))
        fn.assert_not_awaited()
        context.get_using_provider_async.side_effect = OSError
        self.assertFalse(await wants_next_bili_page(context, "qq:private", "再找一页", result=result))

    async def test_new_search_requires_explicit_model_intent_for_the_whole_candidate(self):
        fn = AsyncMock(return_value=SimpleNamespace(completion_text='{"action":"other"}'))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=fn)))
        conditional = "在 B 站搜海豚，否则就当作惩罚"
        self.assertTrue(is_new_bili_search_candidate(conditional))
        self.assertIsNone(await classify_new_bili_search(context, "qq:private", conditional))
        self.assertEqual(json.loads(fn.await_args.kwargs["prompt"])["可能的关键词"], "海豚，否则就当作惩罚")

        request = "海豚的纪录片可以到 B 站帮我找找吗"
        self.assertTrue(is_new_bili_search_candidate(request))
        self.assertFalse(is_new_bili_search_candidate("今天天气挺好"))
        self.assertFalse(is_new_bili_search_candidate("/bili search B 站海豚"))
        fn.return_value = SimpleNamespace(completion_text='{"action":"search","query":"蓝鲸纪录片"}')
        self.assertIsNone(await classify_new_bili_search(context, "qq:private", request))
        fn.return_value = SimpleNamespace(completion_text='{"action":"search","query":"海豚的纪录片"}')
        self.assertEqual(await classify_new_bili_search(context, "qq:private", request), "海豚的纪录片")
