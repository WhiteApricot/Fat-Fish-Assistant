import asyncio

from fat_fish.memory.runtime import ContentCard, Scope, SourceEvent
from test_memory_page_contract import PageFixture


class CardManagement(PageFixture):
    async def publish(self, scope, event, url, summary):
        record = SourceEvent(event, scope, summary, scope.owner, source_kind="content_read",
                             role="confirmed", source_ref=url, delivery_ref=event,
                             authorization_ref="verified",
                             card=ContentCard("Article", summary, url, excerpts=("excerpt",)))
        self.assertEqual(await self.runtime.submit(record), "accepted")
        for _ in range(100):
            hits = await self.runtime.recall("query", (scope,))
            for hit in hits:
                if hit.event_id == event:
                    return hit
            await asyncio.sleep(.03)
        self.fail("Card not published")

    async def test_scope_collision_revision_and_retraction(self):
        url = "https://example.org/a"
        other = Scope("tenant", "another", "private", self.scope.owner)
        await self.publish(other, "foreign", url, "private")
        first = await self.publish(self.scope, "first", url, "same")
        second = await self.publish(self.scope, "second", "https://example.org/b", "same")
        self.assertNotEqual(first.card_id, second.card_id)
        self.assertEqual((await self.call("stats"))["cards"], 2)
        detail = await self.call("memories/detail", id=first.memory_id)
        self.assertEqual(detail["card"]["excerpts"], ["excerpt"])
        with self.assertRaises(NotImplementedError):
            await self.call("memories/update", **dict(detail, text="fabricated"))
        revised = await self.publish(self.scope, "revised", url, "revised")
        self.assertFalse(await self.runtime.evidence_active([first]))
        current, = (await self.call("memories", query=first.card_id, cards=True))["items"]
        self.assertEqual(current["card"]["version"], 2)
        self.assertEqual(current["text"], "revised")
        detail = await self.call("memories/detail", id=current["id"])
        self.assertEqual([r["version"] for r in detail["card"]["history"]], [2, 1])
        await self.runtime.erase(self.scope, event_id="revised")
        self.assertFalse(await self.runtime.evidence_active([revised]))
        self.assertFalse((await self.call("memories", query=first.card_id))["items"])
        self.assertEqual((await self.call("stats"))["cards"], 1)
