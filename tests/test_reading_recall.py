import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import key
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.memory.gateway_runtime import GatewayMemory
from fat_fish.memory.reading_recall import active_refs, background, references
from fat_fish.memory.runtime import ContentCard, MemoryRuntime, SourceEvent
from fat_fish.tasks.bili_exploration import finish_experience
from fat_fish.tasks.owner_reads import OwnerReadTasks
from test_memory_runtime import FaultBackend

VIDEO = "https://www.bilibili.com/video/BV1FAke00000"
NOTE = "https://www.xiaohongshu.com/explore/" + "a" * 24
TITLE = "祈年殿的木结构"
QUERY = '祈年殿木结构的榫卯连接细节。'
SUMMARY = "祈年殿的木结构使用榫卯连接。"


class ReadingRecallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, FFA_BILI_BOT_UID="42", FFA_XHS_BOT_ID="7",
                                     FFA_SHARED_READING_ACCOUNTS="42,7"))
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.publications = directory / "publications"
        self.bridge = GatewayMemory(None)
        self.bridge.settings = {"content_cards": True}
        self.bridge.options = lambda: self.bridge.settings
        self.bridge._reader_authorized = lambda *args, **kwargs: True
        self.runtime = MemoryRuntime(directory / "db", FaultBackend, authorize_source=self.bridge.authorize_source)
        self.bridge.runtime = self.runtime
        await self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)
        self.room = key("qq", "instance", "bot", "private", "peer", "thread")
        self.message = SimpleNamespace(conversation=SimpleNamespace(storage_key=self.room),
                                       sender=SimpleNamespace(subject="actor"))

    async def note(self, public=True):
        return await self.bridge.xhs_read_completed(
            self.message, "owner", "task", "a" * 24, TITLE, SUMMARY, public_verified=public,
            authorize=AsyncMock(return_value=True))

    async def wait_for_card(self, scope, url):
        async with asyncio.timeout(4):
            while not await self.runtime.exact_card(scope, url):
                await asyncio.sleep(.02)

    async def test_bidirectional_and_revocation(self):
        self.assertEqual(await self.note(False), "insufficient_evidence")
        self.assertEqual(await self.note(), "accepted")
        scopes = self.bridge._reading_sources(VIDEO)
        await self.wait_for_card(scopes["xhs"], NOTE)
        hits = await self.bridge.related_readings(VIDEO, TITLE, QUERY)
        self.assertEqual([h.source_ref for h in hits], [NOTE])
        self.assertIn(SUMMARY, background(hits))
        self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, SUMMARY))
        self.assertFalse(await self.bridge.related_readings(NOTE, TITLE, QUERY))
        self.assertFalse(await self.bridge.related_readings(VIDEO, "祈年殿", "祈年殿附近的餐馆"))
        scope = scopes["bili"]
        text = "阅读视频\n内容概括：" + SUMMARY
        event = SourceEvent("video", scope, text, scope.owner, source_kind="content_read",
                            role="confirmed", source_ref=VIDEO, delivery_ref="done",
                            authorization_ref=key("bot-exploration", "42", "owner", self.room, "actor"),
                            card=ContentCard(TITLE, text, VIDEO))
        self.assertEqual(await self.runtime.submit(event), "accepted")
        await self.wait_for_card(scope, VIDEO)
        self.assertEqual([h.source_ref for h in await self.bridge.related_readings(NOTE, TITLE, QUERY)], [VIDEO])
        with patch.dict(os.environ, FFA_SHARED_READING_ACCOUNTS="42,8"):
            self.assertFalse(self.bridge.related_active(VIDEO, hits))
            self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, QUERY))
            self.assertTrue(await self.bridge.related_readings(VIDEO[:-1]+"1", TITLE, QUERY))
        await self.runtime.erase(scopes["xhs"], memory_id=hits[0].memory_id)
        self.assertFalse(self.bridge.related_active(VIDEO, hits))

    async def test_account_reply_carries_no_history_text_and_rechecks_before_submission(self):
        self.assertEqual(await self.note(), "accepted")
        scope = self.bridge._reading_sources(VIDEO)["xhs"]
        await self.wait_for_card(scope, NOTE)
        service = SimpleNamespace(policy_revision=lambda: 7, revision=lambda: 7,
                                  target_allowed=lambda _: True, reply_recorded=lambda *_: False,
                                  submit_reply=AsyncMock())
        proof = {"target": VIDEO, "author": "42", "oid": "123", "comment_type": 1,
                 "public_title": TITLE, "candidate": {"thread_root": "25", "comment_id": "25",
                                                      "trigger": "owned_post_comment", "text": "结构挺特别"}}
        lease = SimpleNamespace(task_id="task", payload={"account_reply": 7, "principal": "owner"},
                                checkpoint={"notices": [{}], "reply_proof": proof,
                                            "reply_context": {"kind": "video", "text": QUERY}})
        writer = AsyncMock(return_value="屋檐也很有特色。")
        tasks = OwnerReadTasks(self.publications.with_name("tasks"), lambda: None, lambda: {},
                               autonomous_comments=service, reading_recall=self.bridge,
                               public_text=lambda _: SimpleNamespace(suggest_reply=writer))
        tasks.store.authorizes_effect = lambda _: True
        session = SimpleNamespace(instance="qq", principal="owner", conversation="owner")
        with patch("fat_fish.external_platform.bili_reply_candidates.mention_admission_rejection",
                   return_value=None):
            draft = await tasks._account_reply_slice(lease, None, session, lambda: True)
            self.assertIn(SUMMARY, writer.await_args.args[1]["reading_background"])
            self.assertNotIn(SUMMARY, str(draft.document))
            await self.runtime.erase(scope, memory_id=draft.document["reading_refs"][0]["memory_id"])
            lease.checkpoint = draft.document
            result = await tasks._account_reply_slice(lease, None, session, lambda: True)
            self.assertEqual(result.document["skipped"], {"reply_not_authorized": 1})
            service.submit_reply.assert_not_awaited()

    async def test_bili_deep_read_references_note_after_independent_summary(self):
        self.assertEqual(await self.note(), "accepted")
        await self.wait_for_card(self.bridge._reading_sources(VIDEO)["xhs"], NOTE)
        current = dict(status="complete", authentication="anonymous", source={"url": VIDEO},
                       metadata={"title": TITLE}, summary={"status": "generated", "text": QUERY})
        lease = SimpleNamespace(payload={"principal": "owner", "exploration": {"kind": "owner"}},
                                task_id="bili-task", checkpoint={"experience_evidence": current})
        tasks = SimpleNamespace(memory_handoff=AsyncMock(return_value="accepted"),
                                reading_recall=self.bridge, card_indexed=None, autonomous_comments=None,
                                _compact_exploration=lambda evidence: evidence)
        result = await finish_experience(tasks, lease, self.message, None, AsyncMock(return_value=True), None)
        self.assertNotIn("related_readings", tasks.memory_handoff.await_args.args[3])
        self.assertEqual(result.document["summary"]["text"], QUERY)
        refs = result.document["related_readings"]
        self.assertEqual([ref["source_ref"] for ref in refs], [NOTE])
        self.assertNotIn(SUMMARY, str(result.document))
        current["authentication"] = "verified_bot"
        with patch.object(self.bridge, "related_readings", AsyncMock()) as search:
            await finish_experience(tasks, lease, self.message, None, AsyncMock(return_value=True), None)
            search.assert_not_awaited()

    async def test_no_lookup_outside_instance_or_after_source_grant_revoked(self):
        self.assertEqual(await self.note(), "accepted")
        await self.wait_for_card(self.bridge._reading_sources(VIDEO)["xhs"], NOTE)
        hits = await self.bridge.related_readings(VIDEO, TITLE, QUERY)
        self.assertTrue(hits)
        with patch.dict(self.bridge.settings, bot_namespace="another"):
            self.assertFalse(self.bridge.related_active(VIDEO, hits))
            self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, QUERY))
        self.bridge._reader_authorized = lambda *args, **kwargs: False
        with patch("fat_fish.memory.reading_recall.rank") as rank:
            self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, QUERY))
            rank.assert_not_called()
        self.assertFalse(active_refs(self.bridge, VIDEO, references(hits)))

    async def test_strong_private_match_is_never_scored(self):
        scope = self.bridge._reading_scope()
        text = "仅登录后可读\n内容概括：" + SUMMARY + " 合成私人标记"
        event = SourceEvent("account-read", scope, text, scope.owner, source_kind="content_read",
                            role="confirmed", source_ref=VIDEO, delivery_ref="private",
                            authorization_ref=key("ffa-reader", "account-read", "42", "owner",
                                                  self.room, "actor"),
                            card=ContentCard(TITLE, text, VIDEO))
        self.assertEqual(await self.runtime.submit(event), "accepted")
        await self.wait_for_card(scope, VIDEO)
        with patch("fat_fish.memory.reading_recall.rank") as rank:
            self.assertFalse(await self.bridge.related_readings(NOTE, TITLE, QUERY))
            rank.assert_not_called()

    async def test_revised_draft_preserves_only_source_ids_and_blocks_after_erasure(self):
        self.assertEqual(await self.note(), "accepted")
        scope = self.bridge._reading_sources(VIDEO)["xhs"]
        await self.wait_for_card(scope, NOTE)
        hits = await self.bridge.related_readings(VIDEO, TITLE, QUERY)
        ledger = PublicationStore(self.publications)
        ledger.save("owner", "draft", {"body": "first"}, previous_version=0,
                    reading_refs={VIDEO: references(hits)})
        ledger.save("owner", "draft", {"body": "second"}, previous_version=1)
        restarted = PublicationStore(self.publications)
        refs = restarted.reading_refs("owner", "draft", 2)[VIDEO]
        self.assertNotIn(SUMMARY, str(refs))
        self.assertEqual(restarted.reading_refs("other", "draft", 2), {})
        self.assertTrue(active_refs(self.bridge, VIDEO, refs))
        await self.runtime.erase(scope, memory_id=hits[0].memory_id)
        self.assertFalse(active_refs(self.bridge, VIDEO, refs))

    async def test_fail_closed(self):
        with patch.object(self.runtime.cards, "related", side_effect=TimeoutError) as search:
            for invalid in (NOTE + "?token=123", VIDEO + "#1", "", "https://example.org"):
                self.assertFalse(await self.bridge.related_readings(invalid, TITLE, QUERY))
            self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, "密码为abc"))
            search.assert_not_called()
            self.assertFalse(await self.bridge.related_readings(VIDEO, TITLE, QUERY))
            search.assert_called_once()
