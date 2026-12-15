"""Native read receipts must not turn a user's opinion into a shared page fact."""
import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.integrations import web_search


class WebCardIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        module = ModuleType("astrbot.core.agent.tool")
        module.FunctionTool = SimpleNamespace
        module.ToolSet = list
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))
        self.enterContext(patch.object(web_search, "bind_native_tool"))

    async def capture(self, url, *, signature="signed", override=None, **metadata):
        text = f"请阅读 {url} 我觉得这篇很糟糕，私聊代号松果。作者怎么说？"
        state = {"_ffa_external_scope": "read", "_ffa_platform_admission": SimpleNamespace(principal_id="user"),
                 "_ffa_message_event": SimpleNamespace(text=text, conversation=SimpleNamespace(storage_key="room"))}
        event = SimpleNamespace(message_str=text, get_extra=state.get, set_extra=state.__setitem__)
        request = SimpleNamespace(func_tool=None, system_prompt="")
        call = dict(kind="read_link", status="completed", signature=signature,
                    page=dict(url=override or url, title="页面标题", **metadata))
        reply = dict(content=json.dumps(dict(answer="资料提取", source_summary="页面正文的摘要")),
                     server_tool_calls=[dict(calls=[call])])
        callback = AsyncMock()
        with patch.object(web_search.DeepSeekChatBot, "web", AsyncMock(return_value=reply)) as read:
            tool = web_search.offer_search(event, request, {}, may_search=lambda: True,
                                           resolved_key="fixture", on_read=callback)
            await web_search.read_requested_page(event, request, tool)
        if read.await_count:
            read.assert_awaited_once()
            messages, = read.await_args.args
            self.assertEqual(len(messages), 1)
            self.assertIn(url, messages[0]["content"])
            self.assertNotIn("松果", messages[0]["content"])
            self.assertNotIn("糟糕", messages[0]["content"])
            self.assertNotIn("作者怎么说", messages[0]["content"])
        return callback

    async def test_exact_signed_public_page(self):
        url = "https://example.com"
        callback = await self.capture(url + "/", override=url)
        callback.assert_awaited_once()
        self.assertEqual(callback.await_args.args[:4], (url, "页面标题", "页面正文的摘要", ()))
        self.assertEqual(callback.await_args.kwargs, {"shareable": True})
        public = await self.capture("https://docs.example.org/intro", visibility="public",
                                    authentication="anonymous", indexable=True)
        self.assertEqual(public.await_args.kwargs, {"shareable": True})

    async def test_restricted_or_unverified(self):
        root = "https://example.org"
        for suffix, metadata in (("/article", {}), ("", {"authentication":"verified_bot"}),
                                 ("", {"signature":""}), ("", {"noindex":True}),
                                 ("", {"content":"仅自己可见"}), ("", {"visibility":"private"}),
                                 ("", {"final_url":root + "/other"}),
                                 ("/share/abc", {"visibility":"public", "authentication":"anonymous",
                                                 "indexable":True})):
            with self.subTest(suffix=suffix, metadata=metadata):
                callback = await self.capture(root + suffix, **metadata)
                callback.assert_awaited_once()
                self.assertFalse(callback.await_args.kwargs)
        for suffix in ("?token=private", "?access_token=secret", "#private"):
            (await self.capture(root + suffix)).assert_not_awaited()
        (await self.capture(root, override=root + "/different")).assert_not_awaited()
