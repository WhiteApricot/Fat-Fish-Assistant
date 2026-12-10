import asyncio
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.external_platform.bili_card_evidence import evidence_versions
from fat_fish.external_platform.bili_reply_candidates import read_reply_context, reply_context_current
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.memory.gateway_runtime import _short_visual_main
from fat_fish.memory.runtime import ContentCard, MemoryRuntime, Scope, SourceEvent
from test_memory_runtime import FaultBackend


TARGET = "https://www.bilibili.com/opus/5656"
REFERENCE = resolve(TARGET)


def dynamic(text, authentication="anonymous"):
    return {"source": asdict(REFERENCE), "status": "complete", "authentication": authentication,
            "body_available": True, "text": text, "metadata": {"author_id": "42", "published_at": 1200}}


def prepared(source, prefix="owned_post_comment"):
    return {"target": TARGET, "oid": "81", "comment_type": 11,
            "candidate": {"text": "青枫站的电梯在哪里？", "trigger": prefix},
            "public_context_proof": {"source": source, "observed_at": time.time()}}


class BiliCardContextTests(unittest.IsolatedAsyncioTestCase):
    def test_visual_main_needs_four_distinct_in_duration_observations(self):
        text = "列车进站后打开车门。"
        result = {"metadata": {"parts": [{"duration_seconds": 6}], "part_count": 1}, "text": text,
                  "vision": {"status": "analyzed", "main_content": text,
                             "observations": [{"requested_seconds": when, "text": text}
                                              for when in (0.5, 2, 4, 5.5)]}}
        self.assertTrue(_short_visual_main(result))
        result["vision"]["observations"][-1]["requested_seconds"] = 4
        self.assertFalse(_short_visual_main(result))

    async def test_exact_published_card_and_private_scope(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        runtime = MemoryRuntime(root / "governance.db", FaultBackend, authorize_source=lambda *_: True)
        await runtime.start()
        self.addAsyncCleanup(runtime.close)
        private = Scope("tenant", "bot", "private", "owner")
        public = Scope("tenant", "bot", "public", "bot")
        source, = evidence_versions(REFERENCE, dynamic("青枫站的公开电梯目前开放。", "verified_bot"))
        card = ContentCard("动态", "主人仅账号可读的摘要", TARGET, provenance=source)

        def event(scope, suffix):
            return SourceEvent(suffix, scope, card.summary, scope.owner, source_kind="content_read",
                               role="confirmed", source_ref=TARGET, delivery_ref=suffix,
                               authorization_ref="verified", card=card)

        self.assertEqual(await runtime.submit(event(public, "wrong")), "denied")
        self.assertEqual(await runtime.submit(event(private, "good")), "accepted")
        async with asyncio.timeout(3):
            while (published := await runtime.exact_card(private, TARGET)) is None:
                await asyncio.sleep(.01)
        self.assertEqual(published["provenance"], source)
        self.assertIsNone(await runtime.exact_card(public, TARGET))
        self.assertIsNone(await runtime.exact_card(private, TARGET + "7"))
        await runtime.erase(private, memory_id=published["memory_id"])
        self.assertIsNone(await runtime.exact_card(private, TARGET))

    async def test_cross_day_owned_reply_reuses_card_without_a_draft_read_and_blocks_changed_source(self):
        current = dynamic("车站公告：\n" + "全线建设工作推进。\n" * 400 + "青枫站的电梯位于北侧。")
        source, = evidence_versions(REFERENCE, current)
        proof = prepared(source)
        card = {"card_id": "my-card", "card_version": 5, "provenance": source}
        lookup = AsyncMock(return_value=card)
        allowed = AsyncMock(return_value=True)
        provider = AsyncMock(return_value=json.dumps(current))
        with patch("fat_fish.external_platform.bili_reply_candidates.read_target", provider):
            context = await read_reply_context(TARGET, proof, allowed, lookup_public_card=lookup)
            provider.assert_not_awaited()
            self.assertEqual(context["card_version"], 5)
            self.assertIn("青枫站的电梯位于北侧", context["text"])
            self.assertTrue(context["excerpted"])
            self.assertLessEqual(len(context["text"].encode()), 4800)
            self.assertTrue(await reply_context_current(TARGET, context, lookup))
            provider.assert_awaited_once_with(TARGET, public_only=True)
            provider.return_value = json.dumps(dynamic("公告改动，青枫站电梯已暂停服务。"))
            self.assertFalse(await reply_context_current(TARGET, context, lookup))
            lookup.return_value = None
            count = provider.await_count
            self.assertFalse(await reply_context_current(TARGET, context, lookup))
            self.assertEqual(provider.await_count, count)

    async def test_private_and_stale_cards_cannot_supply_public_context(self):
        old, = evidence_versions(REFERENCE, dynamic("私域青枫站材料", "verified_bot"))
        fresh = dynamic("青枫站的当前公开正文。")
        stale, = evidence_versions(REFERENCE, dynamic("昨天的公开正文。"))
        provider = AsyncMock(return_value=json.dumps(fresh))
        for card_source in (old, stale, None):
            lookup = AsyncMock(return_value={"card_id": "old", "card_version": 1, "provenance": card_source})
            notice = prepared(stale)
            notice["public_context_proof"]["observed_at"] -= 90
            with patch("fat_fish.external_platform.bili_reply_candidates.read_target", provider):
                result = await read_reply_context(TARGET, notice, AsyncMock(return_value=True), lookup_public_card=lookup)
            self.assertEqual(result["text"], fresh["text"])
            self.assertNotIn("card_id", result)

    async def test_direct_reply_reads_only_the_requested_part_and_time_and_revalidates(self):
        target = "https://www.bilibili.com/video/BV1FAke00000"
        proof = {"target": target, "oid": "81", "comment_type": 1,
                 "candidate": {"trigger": "direct_reply", "text": "第2P 01:20 的字幕说了什么？"}}
        intent = {"action": "read", "fields": ["subtitles"], "part": 2}
        sample = {"source": asdict(resolve(target)), "authentication": "anonymous", "metadata": {"aid": "81"},
                  "subtitles": {"part": 2, "status": "sampled", "authentication": "anonymous",
                                "sample": [{"start_seconds": 1, "end_seconds": 2, "text": "开头"},
                                           {"start_seconds": 79, "end_seconds": 82, "text": "检票设备在右侧"}]}}
        coords = {"oid": "81", "comment_type": 1}
        reader = AsyncMock(return_value=json.dumps(sample))
        with patch("fat_fish.external_platform.bili_reply_candidates.focused_video_read", reader):
            context = await read_reply_context(target, proof, AsyncMock(return_value=True), intent=intent,
                                               coords=coords, allow_fetch=lambda: True)
            self.assertIn("检票设备在右侧", context["text"])
            self.assertNotIn("开头", context["text"])
            self.assertEqual(reader.await_args.args, (target, {"subtitles"}, 2))
            self.assertFalse(reader.await_args.kwargs["account_reads"])
            self.assertTrue(await reply_context_current(target, context, proof=proof, authorize=lambda: True))
            sample["subtitles"]["sample"][1]["text"] = "检票设备在左侧"
            reader.return_value = json.dumps(sample)
            self.assertFalse(await reply_context_current(target, context, proof=proof, authorize=lambda: True))
