"""Offline XHS exploration, reauthorization, deduplication and scheduled drafts."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.external_platform.xhs_notes import Target
from fat_fish.gateway.xhs_explore import handle_explore, tick
from fat_fish.tasks.xhs_explore import Schedule, ExploreStore, CST, DAY

BOT, NOTE, OTHER, AUTHOR = (str(x) * 24 for x in range(1, 5))


class TestExplore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = ExploreStore(self.root, BOT)
        addr = ProviderId("qq", "instance")
        self.room = Conversation(addr, "bot", ChatKind.PRIVATE, "owner", "thread")
        self.sender = Account(addr, "owner")
        self.msg = MessageEvent(self.room, self.sender, "event", 100, "private request")
        self.owner = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        self.provider = SimpleNamespace(bot="bot", capabilities={Capability.TEXT, Capability.PUSH},
                                        observed_private_rooms=lambda _: [self.room])
        self.runtime = SimpleNamespace(
            connections={addr: SimpleNamespace(enabled=True, provider=self.provider)},
            identities=SimpleNamespace(accounts_for=lambda *_: [self.sender], principal_id=lambda _: "principal"),
            authorize=lambda _: self.owner, send=AsyncMock(return_value=True))
        self.gateway = SimpleNamespace(communication=lambda: self.runtime)
        self.card = dict(title="古建筑", desc="木构历史与斗拱形制的演变及建筑保存方法",
                         note_id=NOTE, user={"user_id": AUTHOR}, public_verified=True)
        rows = [(Target(OTHER), "不感兴趣"), (Target(NOTE), "古建筑"), (Target(NOTE), "古建筑")]
        self.client = SimpleNamespace(account=BOT, root=self.root, feed=AsyncMock(return_value=rows),
                                      search=AsyncMock(return_value=rows), read=AsyncMock(return_value=self.card))
        mock = patch("fat_fish.gateway.xhs_explore.deep", new_callable=AsyncMock, return_value="已读")
        self.deep = mock.start()
        self.addCleanup(mock.stop)

    async def cmd(self, args):
        return await handle_explore(self.gateway, self.msg, "principal", args, self.client, BOT, self.root,
                                    runtime=self.runtime, event=None)

    async def test_explore_and_share(self):
        await self.cmd("interest bot add 古建筑")
        await self.cmd("interest mine add 木构")
        self.assertIn("已读", await self.cmd("explore run"))
        self.client.search.assert_awaited_once_with("古建筑")
        self.assertEqual([call.args for call in self.client.read.await_args_list], [(OTHER,), (NOTE,)])
        self.deep.assert_awaited_once()
        self.assertIn("推荐号", await self.cmd("recommend"))
        self.assertNotIn("推荐号", await self.cmd("recommend"))
        self.assertIn("已提交", await self.cmd("share here"))
        self.assertNotIn("已提交", await self.cmd("share here"))
        self.runtime.send.assert_awaited_once()
        self.assertNotIn("木构", self.runtime.send.await_args.args[2].text)

    async def test_ambiguous_target(self):
        await self.cmd("explore exclude 不感兴趣")
        await self.cmd("explore run")
        self.assertIn("推荐号", await self.cmd("recommend"))
        self.provider.observed_private_rooms = lambda _: [self.room, self.room]
        self.assertNotIn("已提交", await self.cmd("share qq"))
        self.runtime.send.assert_not_awaited()

    async def test_changed_source_and_unknown_delivery(self):
        original = self.card["desc"]
        await self.cmd("interest bot add 古建筑")
        await self.cmd("explore run")
        await self.cmd("recommend")
        self.card["desc"] = "编辑过"
        self.assertNotIn("已提交", await self.cmd("share qq"))
        self.card["desc"] = original
        self.runtime.send.side_effect = TimeoutError
        self.assertIn("不重复", await self.cmd("share qq"))
        await self.cmd("share qq")
        self.runtime.send.assert_awaited_once()

    async def test_restricted(self):
        self.card["public_verified"] = False
        await self.cmd("explore run")
        self.deep.assert_not_awaited()
        self.assertNotIn("推荐号", await self.cmd("recommend"))
        self.assertFalse(self.db.recent(Schedule("principal", self.room.storage_key), 0))

    async def test_repeat_tick(self):
        await self.cmd("explore exclude 不感兴趣")
        await self.cmd("explore on")
        await self.cmd("daily-recommendation on qq 12")
        await self.cmd("policy schedule 12 1")
        await self.cmd("policy on both")
        at_noon = datetime(2030, 1, 12, 12, 0, tzinfo=CST).timestamp()
        with patch("fat_fish.gateway.xhs_explore.time.time", return_value=at_noon):
            await tick(self.gateway, self.client, AsyncMock(return_value=True))
            await tick(self.gateway, self.client, AsyncMock(return_value=True))
            draft = await self.cmd("policy reconcile")
            self.assertIn("未发布", draft)
            self.assertIn("木构历史", draft)
            self.assertIn("木构历史", await self.cmd("policy preview"))
            self.card["public_verified"] = False
            self.assertNotIn("木构历史", await self.cmd("policy reconcile"))
            self.assertNotIn("木构历史", await self.cmd("policy preview"))
        self.runtime.send.assert_awaited_once()
        self.deep.assert_awaited_once()

    async def test_revoked(self):
        await self.cmd("explore on")
        self.owner = None
        with patch("fat_fish.gateway.xhs_explore.time.time", return_value=4*3600):
            await tick(self.gateway, self.client, AsyncMock(return_value=True))
        self.client.feed.assert_not_awaited()
        self.assertIn("主人", await self.cmd("recommend"))

    def test_rolling_and_expiry(self):
        p = Schedule("principal", self.room.storage_key, budget=1, digest="summary",
                     digest_hour=12, expiry=5*3600)
        self.assertTrue(self.db.reserve(p, NOTE, DAY))
        self.assertFalse(self.db.reserve(p, OTHER, 2*DAY-1))
        self.assertTrue(self.db.reserve(p, OTHER, 2*DAY))
        self.assertTrue(p.due(4*3600))
        self.assertFalse(p.due(4*3600+DAY))
        self.assertFalse(replace(p, digest="").due(4*3600))
        self.assertIsNotNone(self.db.offer(p, NOTE, DAY))
        self.assertIsNone(self.db.offer(p, NOTE, 2*DAY-1))
        self.assertIsNotNone(self.db.offer(p, NOTE, 2*DAY))
