import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.integrations import web_search
from fat_fish.integrations.qq_bili_card import RecentCardReads


class DynamicFollowupTests(unittest.IsolatedAsyncioTestCase):
    url = "https://www.bilibili.com/opus/1234"
    question = "有意思那条评论下边有人回复吗"
    comments = (("76543", "这个有意思"), ("98765", "路过"))

    def setUp(self):
        module = ModuleType("astrbot.core.agent.tool")
        module.FunctionTool = SimpleNamespace
        module.ToolSet = list
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))
        self.enterContext(patch.object(web_search, "bind_native_tool"))

    async def entry(self, text, previous=None, platform="qq", decision="1"):
        room = SimpleNamespace(kind=ChatKind.PRIVATE, storage_key="room", provider=SimpleNamespace(platform=platform))
        state = {"_ffa_message_event": SimpleNamespace(text=text, conversation=room, media=(), reply_to=None),
                 "_ffa_platform_admission": SimpleNamespace(principal_id="principal", role=Role.OWNER),
                 "_ffa_previous_dynamic_comments": previous}
        event = SimpleNamespace(message_str=text, get_extra=state.get, set_extra=state.__setitem__)
        request = SimpleNamespace(func_tool=None, system_prompt="")
        with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", AsyncMock(
                return_value=decision if previous else "both")):
            await web_search.prepare_external_scope(None, event)
        tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="")
        return event, request, tool

    async def test_verified_delivery_then_unique_thread(self):
        sample = {"source": {"url": self.url}, "authentication": "anonymous", "status": "complete",
                  "comments": {"authentication": "anonymous", "status": "sampled",
                               "items": [dict(id=k, text=v) for k, v in self.comments]}}
        event, request, tool = await self.entry("再看看这条" + self.url + "?spm_id_from=1 写的是啥，评论里都在说啥")
        with patch.object(web_search.bilibili_read, "read_target", AsyncMock(return_value=json.dumps(sample))):
            await web_search.read_requested_page(event, request, tool)
        self.assertEqual(event.get_extra("_ffa_dynamic_comments"), self.comments)
        self.assertEqual(event.get_extra("_ffa_qq_card_read_receipt"), (self.url, False, None))
        now = [1]
        reads = RecentCardReads(clock=lambda: now[0])
        token, _ = reads.begin("scope")
        reads.remember("scope", token, self.url, ("input",), comments=self.comments)
        self.assertIsNone(reads.begin("elsewhere")[1])
        previous = reads.begin("scope")[1]
        context = (previous.url, previous.comments, lambda: reads.current(previous))
        for platform in ("qq", "lark"):
            event, request, tool = await self.entry(self.question, context, platform)
            self.assertIsNotNone(tool)
            self.assertTrue(web_search.dynamic_read_turn(event))
            self.assertTrue(web_search.scoped_bili_comment_question(event, self.question))
            payload = dict(sample, thread={"status": "sampled", "root": "76543",
                                           "items": [{"text": "实际公开回复", "parent": "76543"}]})
            read = AsyncMock(return_value=json.dumps(payload))
            with patch("fat_fish.integrations.bili_chat_dynamic.read_dynamic_thread", read):
                await web_search.read_requested_page(event, request, tool)
            self.assertEqual(read.await_args.args, (self.url, "76543"))
            self.assertIn("实际公开回复", request.system_prompt)
            self.assertIn("已核验原评论下有回复", request.system_prompt)
            self.assertNotIn("76543", request.system_prompt)
            self.assertNotIn("重新提供链接", request.system_prompt)
        now[0] += 121
        self.assertIsNone((await self.entry(self.question, context, decision=None))[2])

    async def test_ambiguous_and_revoked(self):
        ambiguous = (self.url, self.comments + (("10", "也有意思"),), lambda: True)
        ambiguous_event, request, tool = await self.entry(self.question, ambiguous, decision="ambiguous")
        self.assertTrue(web_search.dynamic_read_turn(ambiguous_event))
        other, _, _ = await self.entry("查询开关", ambiguous, decision="chat")
        self.assertFalse(web_search.dynamic_read_turn(other))
        unavailable, prompt, tool = await self.entry(self.question, ambiguous, decision=None)
        self.assertTrue(web_search.dynamic_read_turn(unavailable))
        self.assertIn("补充评论原文", prompt.system_prompt)
        self.assertIsNone(tool)
        self.assertIn("补充评论原文", request.system_prompt)
        current = [True]
        event, request, tool = await self.entry(self.question, (self.url, self.comments, lambda: current[0]))
        current[0] = False
        with patch("fat_fish.integrations.bili_chat_dynamic.read_dynamic_thread") as read:
            await web_search.read_requested_page(event, request, tool)
            read.assert_not_awaited()
        self.assertIn("权限已变化", request.system_prompt)
