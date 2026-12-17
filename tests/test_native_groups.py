"""Native dashboard group authorization, filtering and revocation."""
import asyncio
from unittest.mock import AsyncMock

from fat_fish.memory.runtime import Scope, SourceEvent
from test_memory_page_contract import PageFixture


class DashboardGroupTests(PageFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.page.dashboard_scope = lambda: (self.scope, "verified")
        self.one = Scope("tenant", "bot", "group", "room-one")
        self.two = Scope("tenant", "bot", "group", "room-two")
        self.off = Scope("tenant", "bot", "group", "disabled")
        self.other = Scope("tenant", "bot", "private", "other")
        self.rooms = ((self.one, "群甲"), (self.two, "群乙"), (self.off, "未启用"))
        self.bridge.dashboard_groups = AsyncMock(return_value=self.rooms)
        for group in (self.one, self.two):
            await self.runtime.set_enabled(group, True)
        for i, (scope, actor, text) in enumerate((
                (self.scope, self.scope.owner, "个人事实"), (self.other, "other", "他人私聊"),
                (self.one, "speaker-one", "共同话题甲"), (self.two, "speaker-two", "共同话题乙"))):
            event = SourceEvent(str(i), scope, text, actor, authorization_ref="verified", occurred_at=i + 10)
            self.assertEqual(await self.runtime.submit(event), "accepted")
        for _ in range(100):
            with self.runtime._db() as db:
                if db.execute("SELECT COUNT(*) FROM publication WHERE visible=1").fetchone()[0] == 4:
                    return
            await asyncio.sleep(.025)
        self.fail("group fixture not published")

    async def native(self, path, **data):
        return await self.page.dispatch_native(path, "admin", data)

    async def test_group_channels_graph_and_readonly_detail(self):
        stats = await self.native("stats")
        self.assertEqual(stats["sessions"], {"我的私聊": 1, "群甲": 1, "群乙": 1})
        channels = (await self.native("channels"))["channels"]
        self.assertEqual({c["scope"] for c in channels}, set(stats["sessions"]))
        self.assertEqual((await self.native("memories"))["total"], 3)
        item, = (await self.native("memories", session_id="群甲"))["items"]
        self.assertEqual(item["content"], "共同话题甲")
        self.assertTrue(item["readonly"])
        self.assertNotIn("speaker-one", str(item))
        key = dict(memory_id=item["id"])
        self.assertEqual(await self.native("memories/detail", **key), item)
        graph = await self.native("graph/query", session_id="群乙", query="共同话题")
        self.assertEqual([node["label"] for node in graph["nodes"]], ["共同话题乙"])
        self.assertFalse((await self.native("graph/query", session_id="群乙", **key))["nodes"])
        self.assertEqual((await self.native("memories", keyword="他人私聊"))["total"], 0)
        self.bridge.dashboard_groups.reset_mock()
        self.assertEqual((await self.native("profiles"))["total"], 1)
        self.assertEqual((await self.call("memories"))["total"], 1)
        self.assertFalse((await self.call("recall/test", query="共同话题", session_id="群甲"))["items"])
        self.assertEqual((await self.native("memories", session_id="我的私聊"))["total"], 1)
        for action, body in (
                ("profiles/update", dict(id=str(item["id"]))),
                ("profiles/delete", dict(id=str(item["id"]))),
                ("memories/update", dict(key, field="content", value="改写")),
                ("memories/batch-delete", dict(memory_ids=[item["id"]]))):
            with self.assertRaises(LookupError):
                await self.native(action, **body)
        self.bridge.dashboard_groups.assert_not_awaited()

    async def test_revoked_group_disappears_from_trace_detail_and_results(self):
        item, = (await self.native("memories", session_id="群甲"))["items"]
        recall = await self.native("recall/test", query="共同话题", session_id="群甲")
        hit, = recall["results"]
        self.assertEqual(hit["content"], "共同话题甲")
        self.assertEqual(hit["metadata"]["session_id"], "群甲")
        self.assertEqual((await self.native("traces"))["traces"][0]["scope"], "群甲")
        self.bridge.dashboard_groups.return_value = self.rooms[1:]
        with self.assertRaises(PermissionError):
            await self.page.dispatch_native("traces/<trace_id>", "admin", {}, trace_id=recall["trace"])
        with self.assertRaises(LookupError):
            await self.native("memories/detail", memory_id=item["id"])
        self.assertFalse((await self.native("recall/test", query="共同话题", session_id="群甲"))["results"])
        self.assertNotIn("共同话题甲", str(await self.native("graph/overview")))
        await self.runtime.set_enabled(self.two, False)
        self.assertEqual((await self.native("memories"))["total"], 1)

    async def test_source_recheck_private_scope_injection_and_midflight_revocation(self):
        self.runtime.authorize_source = lambda ref, actor: actor != "speaker-one"
        self.assertEqual((await self.native("memories", session_id="群甲"))["total"], 0)
        self.bridge.dashboard_groups.return_value = ((self.other, "冒充群"),)
        with self.assertRaises(PermissionError):
            await self.native("memories")
        self.bridge.dashboard_groups.side_effect = [self.rooms, self.rooms[1:]]
        with self.assertRaises(PermissionError):
            await self.native("stats")
