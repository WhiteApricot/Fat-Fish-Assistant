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
        self.room = SimpleNamespace(provider="qq", kind=ChatKind.PRIVATE)
        self.message = SimpleNamespace(conversation=self.room, sender="owner")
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
        self.assertEqual((actor, room, operation), ("owner", self.room, "bili-discovery:task"))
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

    async def test_search_and_next_page_attach_auto_delivery(self):
        self.tasks.submit_search = Mock(return_value="first")
        self.tasks.submit_next_search = Mock(return_value="second")
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        with patch.object(self.gateway, "_start_external_reads", return_value=self.tasks), patch.object(
            self.gateway, "_notify_bili_discovery", return_value=True
        ) as schedule:
            first = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "search", "query"), object())
            second = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "results", "next"), object())
        self.assertNotIn("/bili results", first)
        self.assertNotIn("/bili results", second)
        self.assertEqual([call.args[-1] for call in schedule.call_args_list], ["first", "second"])
