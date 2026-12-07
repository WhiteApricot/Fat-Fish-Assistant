from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.gateway.platform_gateway import PlatformGateway


class BiliDiscoveryDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.gateway = PlatformGateway(private=Path(self.folder))
        self.room = SimpleNamespace(provider="qq", kind=ChatKind.PRIVATE, storage_key="room")
        self.sender = SimpleNamespace(storage_key="owner")
        self.message = SimpleNamespace(conversation=self.room, sender=self.sender, reply_to=None, media=(), text="")
        self.recalled = Mock(return_value=False)
        self.runtime = SimpleNamespace(
            connections={"qq": SimpleNamespace(provider=SimpleNamespace(is_recalled=self.recalled))},
            send=AsyncMock(return_value=True),
        )
        self.tasks = SimpleNamespace(
            _platform_account=lambda: "bot",
            authorized=Mock(return_value=True),
            status=Mock(side_effect=[
                {"state": "leased", "result": {"reason": "waiting_for_verified_teardown"}},
                {"state": "succeeded", "result": {
                    "status": "related", "anchor": "https://www.bilibili.com/video/BV11TCgz8EFb",
                    "items": [{"title": "测试候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
                }},
            ]),
            scheduler=SimpleNamespace(notify=Mock()),
        )

    async def test_completes_and_replies_to_original_room_once(self):
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            self.assertTrue(self.gateway._notify_bili_discovery(
                self.tasks, self.runtime, self.message, "principal", "task"))
            job = self.gateway._discovery_replies["task"]
            self.assertTrue(self.gateway._notify_bili_discovery(
                self.tasks, self.runtime, self.message, "principal", "task"))
            self.assertIs(self.gateway._discovery_replies["task"], job)
            await job
        self.runtime.send.assert_awaited_once()
        actor, room, text, operation = self.runtime.send.await_args.args
        self.assertEqual((actor, room, operation), (self.sender, self.room, "bili-discovery:task"))
        self.assertIn("相关视频候选", text.text)
        self.assertIn("BV11TCgz8EFb", text.text)
        self.assertNotIn("waiting_for_verified_teardown", text.text)
        allowed = self.runtime.send.await_args.kwargs["recheck"]
        self.assertTrue(allowed())
        self.recalled.return_value = True
        self.assertFalse(allowed())

    async def test_cancelled_query_and_revoked_owner_do_not_send(self):
        self.tasks.status.side_effect = None
        self.tasks.status.return_value = {"state": "cancelled", "result": None}
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
            self.tasks.status.reset_mock()
            self.tasks.authorized.return_value = False
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
        self.tasks.status.assert_not_called()
        self.runtime.send.assert_not_awaited()

    async def test_natural_next_page_requires_same_owner_chat_and_delivered_search(self):
        snapshot = {"state": "succeeded", "result": {
            "status": "candidates", "page": 1,
            "items": [{"title": "候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
        }}
        self.tasks.status.side_effect = None
        self.tasks.status.return_value = snapshot
        self.message.text = "下一页"

        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            self.runtime.send.return_value = False
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "first")
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))
            self.runtime.send.return_value = True
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "first")
        self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"), "first")
        self.assertEqual(self.gateway._recent_commands(("principal", self.room.storage_key)),
                         ["bili search：B 站搜索第 1 页结果已送达（候选，未阅读）。"])
        self.message.text = "查下一页"
        self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"), "first")
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "other-principal"))
        other_room = SimpleNamespace(provider="qq", kind=ChatKind.PRIVATE, storage_key="other-room")
        other = SimpleNamespace(**(vars(self.message) | {"conversation": other_room}))
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, other, "principal"))
        self.message.text = "请继续写论文"
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))
        self.message.text = "下一页"
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))

        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        self.recalled.return_value = True
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))
        self.recalled.return_value = False
        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        scope = self.gateway._bili_page_scope(self.message, "principal")
        self.gateway._bili_page_context[scope] = replace(self.gateway._bili_page_context[scope], expires=0)
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal"))

    async def test_contextual_pagination_accepts_embedded_intent_and_verified_native_quotes(self):
        from fat_fish.gateway.quote_context import quote_text_digest

        snapshot = {"state": "succeeded", "result": {
            "status": "candidates", "page": 1,
            "items": [{"title": "绝不发给意图模型的候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
        }}
        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        event = SimpleNamespace(unified_msg_origin="qq:private:owner")
        classifier = AsyncMock(return_value=True)
        with patch("fat_fish.gateway.bili_search_intent.wants_next_bili_page", classifier):
            self.message.text = "都不是我想看的 看下一页"
            self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event),
                             "first")
            classifier.assert_awaited_once_with(self.gateway.context, event.unified_msg_origin,
                                                self.message.text, quoted=False)
            classifier.return_value = False
            self.message.text = "我们换个话题"
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
            classifier.reset_mock()

            verify = AsyncMock(return_value=("-44", quote_text_digest("其他机器人回复")))
            self.runtime.connections["qq"].provider.verify_private_bot_quote = verify
            self.message.reply_to = "-44"
            self.message.text = "下一页"
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
            classifier.assert_not_awaited()
            verify.return_value = ("-44", quote_text_digest("【系统】" + self.gateway._format_bili_discovery(snapshot)))
            self.message.text = "这一批没有合适的，换下一批看看"
            classifier.return_value = True
            self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event),
                             "first")
            classifier.assert_awaited_once_with(self.gateway.context, event.unified_msg_origin,
                                                self.message.text, quoted=True)

    async def test_search_and_next_page_attach_auto_delivery(self):
        self.tasks.submit_search = Mock(return_value="first")
        self.tasks.submit_next_search = Mock(return_value="second")
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        with patch.object(self.gateway, "_start_external_reads", return_value=self.tasks), patch.object(
            self.gateway, "_notify_bili_discovery", return_value=True
        ) as schedule:
            first = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "search", "query"), object())
            next_event = SimpleNamespace(get_extra=lambda key: {"_ffa_bili_expected_page": "first"}.get(key))
            second = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "results", "next"), next_event)
        self.tasks.submit_next_search.assert_called_once_with(self.message, "principal", expected_task="first")
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual([call.args[-1] for call in schedule.call_args_list], ["first", "second"])
