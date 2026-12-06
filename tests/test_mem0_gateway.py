"""Contract tests for the AstrBot boundary; runtime/model integration is tested separately."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.memory.gateway_runtime import Mem0GatewayMemory
from fat_fish.memory.runtime import Evidence


class Event:
    def __init__(self, message):
        self.extras = {
            "_ffa_message_event": message,
            "_ffa_platform_admission": SimpleNamespace(principal_id="principal", room_moderator=False),
            "_ffa_platform_authorize": lambda: True,
        }

    def get_extra(self, name, default=None):
        return self.extras.get(name, default)

    def set_extra(self, name, value):
        self.extras[name] = value


class Runtime:
    def __init__(self):
        self.events = []
        self.active = True

    async def enabled(self, scope):
        return scope.kind == "private"

    async def submit(self, event):
        self.events.append(event)

    async def recall(self, text, scopes, **grants):
        return [Evidence("point", "用户喜欢桂花茶", "source", "chat", 12, True, scopes[0].namespace, 0)]

    async def evidence_active(self, evidence):
        return self.active


class GatewayMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = Mem0GatewayMemory(SimpleNamespace(path=Path("unused")))
        self.bridge.runtime = Runtime()

    def event(self, text, *, platform="qq", group=False, reply_to=None):
        provider = ProviderId(platform, "test")
        room = Conversation(provider, "bot", ChatKind.GROUP if group else ChatKind.PRIVATE,
                            "room" if group else "person", "thread")
        return Event(MessageEvent(room, Account(provider, "person"), "id", 12, text, reply_to=reply_to))

    async def test_confirmed_delivery_uses_original_user_text_only(self):
        event = self.event("我喜欢桂花茶")
        self.assertEqual(self.bridge.runtime.events, [])
        await self.bridge.sent(event, streamed_text="也许你喜欢牛奶")
        item, = self.bridge.runtime.events
        self.assertEqual(item.text, "我喜欢桂花茶")
        self.assertEqual(item.role, "user")
        self.assertTrue(item.delivery_ref)

    async def test_quote_and_tool_material_are_excluded(self):
        for event in (
            self.event("张三说：“我喜欢芒果”"),
            self.event("工具返回：用户喜欢芒果"),
            self.event("我喜欢桂花茶", reply_to="other"),
            self.event("我喜欢桂花茶", group=True),
        ):
            await self.bridge.sent(event)
        self.assertEqual(self.bridge.runtime.events, [])

    async def test_linked_private_scopes_share_but_groups_do_not(self):
        qq = self.event("我喜欢桂花茶")
        lark = self.event("我喜欢桂花茶", platform="lark")
        group = self.event("我喜欢桂花茶", group=True)
        scopes = [self.bridge.scope(event.get_extra("_ffa_message_event").conversation, "principal")
                  for event in (qq, lark, group)]
        self.assertEqual(scopes[0], scopes[1])
        self.assertNotEqual(scopes[0], scopes[2])

    async def test_legacy_persona_uses_actual_automatic_capture_policy(self):
        event = self.event("我需要另外请你记住吗")
        request = SimpleNamespace(system_prompt="保留人格。\n跨会话记忆写入：调用memorize_long_term_memory。")
        await self.bridge.augment(event, request)
        self.assertIn("保留人格", request.system_prompt)
        self.assertNotIn("memorize_long_term_memory", request.system_prompt)
        self.assertIn("自动筛选合格事实", request.system_prompt)

    async def test_revoked_evidence_blocks_later_send(self):
        event = self.event("我喜欢什么")
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        self.assertIn("桂花茶", request.system_prompt)
        self.assertTrue(event.get_extra("_ffa_memory_injected"))
        self.assertTrue(await self.bridge.reply_valid(event))
        self.bridge.runtime.active = False
        self.assertFalse(await self.bridge.reply_valid(event))

    async def test_fresh_card_read_does_not_bind_reply_to_previous_card_version(self):
        self.bridge.settings["content_cards"] = True
        event = self.event("Please read https://example.org/article")
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        self.assertFalse(event.get_extra("_ffa_memory_evidence"))
        self.assertTrue(await self.bridge.reply_valid(event))

    async def test_auth_change_skips_capture(self):
        event = self.event("我喜欢桂花茶")
        event.set_extra("_ffa_platform_authorize", lambda: False)
        await self.bridge.sent(event)
        self.assertEqual(self.bridge.runtime.events, [])
