from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, MessageEvent, ProviderId, key
from fat_fish.external_platform.bili_dm_reply import whale_private_send_delay
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.share import ShareDispatch
from fat_fish.tasks.owner_reads import OwnerReadTasks
from fat_fish.tasks.recommendations import ScheduledRecommendations, _natural_recommendation_text
from fat_fish.tasks.store import TaskStore


class TimedRecommendationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}))
        self.now = datetime.fromisoformat("2026-12-08T09:29:45+08:00").timestamp()
        qq = ProviderId("qq", "fixture-qq")
        lark = ProviderId("lark", "fixture-lark")
        self.qq_actor, self.lark_actor = Account(qq, "source"), Account(lark, "destination")
        self.qq_room = Conversation(qq, "bot-qq", ChatKind.PRIVATE, "source", "source")
        self.lark_room = Conversation(lark, "bot-lark", ChatKind.PRIVATE, "destination", "destination")
        self.source = MessageEvent(self.qq_room, self.qq_actor, "config", 0, "")
        self.recipient = "verified-recipient"
        self.target = "https://www.bilibili.com/video/BV11TCgz8EFb"
        self.proof = SimpleNamespace(memory_id="memo", event_id="evt", revision=1, card_id="card",
                                     card_version=2, synopsis="公开字幕概括", source_ref=self.target)
        qq_provider = SimpleNamespace(bot="bot-qq", capabilities={Capability.PUSH, Capability.TEXT},
                                      observed_private_rooms=lambda actor: (self.qq_room,) if actor == self.qq_actor else ())
        lark_provider = SimpleNamespace(bot="bot-lark", capabilities={Capability.PUSH, Capability.TEXT},
                                       observed_private_rooms=lambda actor: (self.lark_room,) if actor == self.lark_actor else ())
        self.runtime = SimpleNamespace(
            connections={qq: SimpleNamespace(enabled=True, provider=qq_provider),
                         lark: SimpleNamespace(enabled=True, provider=lark_provider)},
            authorize=lambda message: SimpleNamespace(principal_id=self.recipient)
            if (message.sender, message.conversation) in {
                (self.qq_actor, self.qq_room), (self.lark_actor, self.lark_room),
            } else None,
            identities=SimpleNamespace(
                principal_id=lambda actor: self.recipient if actor in {self.qq_actor, self.lark_actor} else None,
                accounts_for=lambda principal, address: (self.lark_actor,)
                if principal == self.recipient and address == lark else (),
            ),
            ready_for_push=AsyncMock(return_value=True), send=AsyncMock(return_value=True),
            outbound_state=lambda *_: None,
        )
        settings = {"external_interests": {"user": {self.recipient: {
            "enabled": True, "revision": 1, "topics": {"小剧场": {}},
        }}}}
        self.bridge = SimpleNamespace(
            runtime=SimpleNamespace(evidence_active=AsyncMock(return_value=True), evidence_active_now=lambda _: True),
            recommend_read_experiences=AsyncMock(return_value=[(self.target, "测试视频", self.proof)]),
        )
        self.tasks = OwnerReadTasks(self.root / "queue.sqlite3", lambda: self.runtime, lambda: settings)
        self.tasks.store.clock = lambda: self.now
        self.store = self.tasks.store

    def configure(self, channel, *, dispatch=None):
        service = ScheduledRecommendations(self.tasks, self.bridge, lambda *_: True, dispatch_external=dispatch)
        self.tasks.recommendations = service
        service.configure(self.source, self.recipient,
                          ("at", "Asia/Taipei", "09:30", "2026-12-09T12:00:00+08:00", channel))
        return service

    async def test_unified_recommendation_sends_once_after_read_and_switches_off_together(self):
        from fat_fish.core.identity import Role

        self.runtime.authorize = lambda _: SimpleNamespace(principal_id=self.recipient, role=Role.OWNER)
        service = self.configure("here")
        self.tasks.summarizer = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock())
        args = ("on", "Asia/Taipei", "09:00", "10:00", "2026-12-09T12:00:00+08:00", "2", "3", "here", "11")
        self.assertTrue(self.tasks.configure_daily_recommendation(self.source, self.recipient, args))
        self.assertTrue(self.tasks.configure_daily_recommendation(self.source, self.recipient, ()))
        owner = self.store.plan("42", kind="owner")
        sending = self.store.recommendation_plans(self.recipient)[self.recipient]["config"]
        self.assertEqual(sending["owner_schedule_revision"], owner["revision"])
        self.assertEqual((owner["config"]["quota"], owner["config"]["videos_per_run"],
                          owner["config"]["send_quota"], sending["trigger"]), (2, 3, 11, "exploration"))
        self.assertEqual(sending["quota"], 11)

        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        source = {"status": "complete", "reading_mode": "public_subtitles", "authentication": "anonymous",
                  "source": {"url": self.target}}
        self.assertIsNone(service.enqueue_exploration(self.source, self.recipient, "mismatch", source,
                                                       exploration_revision=owner["revision"] + 1))
        task = "read-in-owner-window"
        self.proof.event_id = sha256(key("bot-exploration", task, self.target).encode()).hexdigest()
        self.assertIsNotNone(service.enqueue_exploration(self.source, self.recipient, task, source,
                                                          exploration_revision=owner["revision"]))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        self.assertIsNotNone(service.enqueue_exploration(self.source, self.recipient, "queued-before-off", source))
        self.assertFalse(self.tasks.configure_daily_recommendation(self.source, self.recipient, ("off",)))
        self.assertFalse(self.tasks.configure_daily_recommendation(self.source, self.recipient, ()))
        saved = self.store.plan("42", kind="owner")
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["config"], owner["config"])
        self.assertEqual(self.store.recommendation_plans(self.recipient), {})
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.assertEqual(self.runtime.send.await_count, 1)

    def test_legacy_daily_quota_accepts_larger_values_with_pollable_timed_slots(self):
        service = self.configure("here")
        args = ("at", "Asia/Taipei", "09:30", "2026-12-09T12:00:00+08:00", "here", "125")
        config = service.configure(self.source, self.recipient, args)["config"]
        self.assertEqual(config["quota"], 125)
        self.now += 16
        _, active, stop, slot, start = service._window(config)
        self.assertTrue(active)
        self.assertEqual((slot, stop - start), (0, 30))
        for invalid in ("0", "-1", "1.5", "9007199254740992"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                service.configure(self.source, self.recipient, (*args[:-1], invalid))

    def test_unified_save_rolls_back_both_halves_after_invalid_delivery(self):
        original = self.store.save_plan("42", {"quota": 2}, kind="owner", authorize=lambda: True)
        self.store.set_recommendation_plan(self.recipient, {"quota": 1}, authorize=lambda: True)
        with self.assertRaises(TypeError):
            self.store.save_daily_recommendation("42", self.recipient, {"quota": 3},
                                                 {"unsupported": object()}, authorize=lambda: True)
        self.assertEqual(self.store.plan("42", kind="owner")["revision"], original)
        self.assertEqual(self.store.recommendation_plans(self.recipient)[self.recipient]["config"], {"quota": 1})

    async def test_timed_push_only_uses_immutable_selected_observed_lark_route(self):
        service = self.configure("lark")
        plan = service.configure(self.source, self.recipient, ("status",))
        self.assertEqual((plan["config"]["at"], plan["config"]["delivery_room"]),
                         ("09:30", self.lark_room.storage_key))
        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        self.now += 15
        self.runtime.ready_for_push.return_value = False
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()
        self.now += 121
        self.runtime.ready_for_push.return_value = True
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        actor, room, body, _ = self.runtime.send.await_args.args
        self.assertEqual((actor, room), (self.lark_actor, self.lark_room))
        self.assertIn("公开字幕概括", body.text)
        self.assertIn(self.target, body.text)

    async def test_exploration_push_waits_for_exact_card_and_runs_outside_daily_slot(self):
        service = self.configure("lark")
        source = {"status": "complete", "reading_mode": "public_subtitles", "authentication": "anonymous",
                  "source": {"url": self.target}}
        task = "completed-exploration"
        self.assertIsNone(service.enqueue_exploration(self.source, self.recipient, task,
                                                       {**source, "status": "partial"}))
        self.assertIsNotNone(service.enqueue_exploration(self.source, self.recipient, task, source))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()  # The only indexed card is from an older reading.
        self.proof.event_id = sha256(key("bot-exploration", task, self.target).encode()).hexdigest()
        self.now += 5
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        actor, room, body, _ = self.runtime.send.await_args.args
        self.assertEqual((actor, room), (self.lark_actor, self.lark_room))
        self.assertIn(self.target, body.text)
        self.assertEqual(self.bridge.recommend_read_experiences.await_args.kwargs["required_card"],
                         (self.target, self.proof.event_id))
        self.assertTrue(self.store.recommendation_day_reserved(self.recipient, "2026-12-08"))

    def partial_candidate(self):
        return {"status": "partial", "authentication": "anonymous", "origin": "bot_exploration",
                "reading_mode": "public_context_sample",
                "source": {"kind": "video", "native_id": "BV11TCgz8EFb", "url": self.target},
                "metadata": {"title": "无配音的动画短片"}, "description": "介绍动画的制作技法",
                "comments": {"items": [{"text": "转场很有创意"}]},
                "summary": {"status": "generated", "text": "作者展示了动画的转场做法。",
                            "recommendation_eligible": True}}

    async def test_qualified_partial_video_uses_same_dedupe_without_reading_card(self):
        service = self.configure("lark")
        candidate = self.partial_candidate()
        options = {"interest_revision": 1, "exploration_revision": None,
                   "message_text": "这条动画的转场有人夸得很有意思，感觉你会喜欢。"}
        self.assertIsNotNone(service.enqueue_exploration_candidate(self.source, self.recipient, "fresh", candidate, **options))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.now += 86400
        self.assertIsNone(service.enqueue_exploration_candidate(self.source, self.recipient, "again", candidate, **options))
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        actor, room, body, _ = self.runtime.send.await_args.args
        self.assertEqual((actor, room), (self.lark_actor, self.lark_room))
        self.assertEqual(body.text, "这条动画的转场有人夸得很有意思，感觉你会喜欢。\n" + self.target)
        self.assertIn(self.target, body.text)
        self.assertNotIn("已读", body.text)
        self.bridge.recommend_read_experiences.assert_not_awaited()
        self.assertIsNone(self.store.latest_share_token(self.recipient))

    async def test_fresh_candidate_validates_provenance_relevance_and_interest_revision(self):
        service = self.configure("here")
        candidate = self.partial_candidate()
        for invalid in ({**candidate, "authentication": "verified_bot"},
                        {**candidate, "summary": {**candidate["summary"], "recommendation_eligible": False}},
                        {**candidate, "source": {**candidate["source"], "native_id": "BV19RkDzdERE"}},
                        {**candidate, "description": "", "comments": {"items": []}}):
            self.assertIsNone(service.enqueue_exploration_candidate(
                self.source, self.recipient, "invalid", invalid, interest_revision=1, exploration_revision=None))
        self.assertIsNotNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "accepted", candidate, interest_revision=1, exploration_revision=None))
        self.tasks.settings()["external_interests"]["user"][self.recipient]["revision"] += 1
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()

    async def test_descriptive_title_requires_explicit_relevance_and_discloses_its_basis(self):
        service = self.configure("here")
        candidate = {**self.partial_candidate(), "metadata": {"title": "定格动画的灯光布置"},
                     "description": "", "comments": {"items": []}}
        options = {"interest_revision": 1, "exploration_revision": None}
        self.assertIsNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "title-unverified", candidate, **options))
        candidate["summary"].update(recommendation_title_basis=True, text="标题明确提到定格动画的灯光布置。")
        self.assertIsNotNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "title-verified", candidate, **options))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        body = self.runtime.send.await_args.args[2].text
        self.assertIn("《定格动画的灯光布置》可能合你胃口。", body)
        self.assertNotIn("内容概括", body)

    def test_short_model_draft_preserves_complete_sentence_at_delivery_boundary(self):
        sentence = "这段定格动画" * 14 + "。"
        exact = sentence + "鱼" * (125 - len(sentence))
        self.assertEqual(_natural_recommendation_text(exact), exact)
        self.assertEqual(_natural_recommendation_text(exact + "。"), sentence)
        self.assertEqual(_natural_recommendation_text(exact[:-1] + "🐋"), sentence)

    def test_fresh_recommendation_bounded_for_mixed_text_and_emoji(self):
        draft = _natural_recommendation_text("这条 Gradient animation 真的很好玩！🐋 " * 20)
        self.assertIn("Gradient animation", draft)
        self.assertTrue(draft.endswith("…"))
        self.assertLessEqual(len(draft.encode("utf-16-le")), 250)
        self.assertLess(len((draft + "\n" + self.target).encode("utf-16-le")), 600)

    async def test_expired_delivery_preserves_reading_without_drafting_or_sending(self):
        from fat_fish.tasks.bili_exploration import summarize_or_recommend
        from fat_fish.gateway.bili_results import format_bili_discovery

        self.configure("here")
        self.now += 3 * 86400
        lease = SimpleNamespace(payload={"principal": self.recipient, "exploration": {
            "kind": "owner", "deliver_on_complete": True, "bot": "42"}})
        writer = SimpleNamespace(suggest_recommendation=AsyncMock())
        self.tasks.memory_handoff = AsyncMock()
        evidence = dict(self.partial_candidate(), reading_mode="public_context_sample",
                        summary={"status": "generated", "text": "内容概括：作者介绍了动画。"})
        step = await summarize_or_recommend(self.tasks, lease, self.source, None,
            {"recommendation_evidence": evidence}, AsyncMock(return_value=True), writer)
        result = step.document["experience_evidence"]
        self.assertEqual(result["recommendation_skipped"], "expired")
        text = format_bili_discovery({"state": "succeeded", "purpose": "exploration", "result": result})
        self.assertIn("推荐计划已到期", text)
        writer.suggest_recommendation.assert_not_awaited()
        self.runtime.send.assert_not_awaited()

    async def test_private_persona_draft_is_fenced_by_exact_private_delivery_plan(self):
        public_dispatch = AsyncMock(return_value="submitted")
        service = self.configure("here", dispatch=public_dispatch)
        options = {"interest_revision": 1, "exploration_revision": None,
                   "message_text": "这条动画的转场你说不定会喜欢。"}

        def revision():
            return service.configure(self.source, self.recipient, ("status",))["revision"]

        candidate = self.partial_candidate()
        self.assertIsNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "stale", candidate, **options,
            private_persona_plan_revision=revision() + 1))
        self.assertIsNotNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "valid-private", candidate, **options,
            private_persona_plan_revision=revision()))
        with self.store.transaction() as db:
            selected = db.execute("""SELECT json_extract(payload,'$.recommendation.fresh_video.selected_persona')
                                    FROM external_read_task WHERE state='queued'""").fetchone()
        self.assertEqual(tuple(selected), (1,))
        service.configure(self.source, self.recipient,
                          ("at", "Asia/Taipei", "09:30", "2026-12-09T12:00:00+08:00", "bilibili_mention"))
        self.assertIsNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "public", candidate, **options,
            private_persona_plan_revision=revision()))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()
        public_dispatch.assert_not_awaited()

    async def test_fresh_candidate_stages_bili_dm_without_inventing_a_reading_card(self):
        async def dispatch(runtime, message, recipient, token, channel, *, authorize):
            self.assertTrue(authorize())
            offer = self.store.share_offer(token, recipient, scheduled_channel=channel)
            self.assertEqual(offer["evidence"], {"bot": "42", "fresh_video": True, "scheduled_channel": channel})
            self.assertEqual(offer["target"], self.target)
            self.assertEqual(offer["delivery_text"], "《无配音的动画短片》可能合你胃口。\n" + self.target)
            self.assertTrue(self.store.claim_share(token, recipient, channel, "receiver", scheduled=True))
            return "unknown"

        publisher = AsyncMock(side_effect=dispatch)
        service = self.configure("bilibili_dm", dispatch=publisher)
        candidate = self.partial_candidate()
        candidate["summary"]["text"] = "存在相关性，但证据未充分覆盖视频内容。"
        self.assertIsNotNone(service.enqueue_exploration_candidate(
            self.source, self.recipient, "fresh-bili", candidate,
            interest_revision=1, exploration_revision=None, message_text="额外链接 https://example.com"))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        publisher.assert_awaited_once()
        self.runtime.send.assert_not_awaited()
        self.assertIn(self.target, self.store.recommendation_exclusions(self.recipient))

    async def test_exploration_push_respects_plan_revocation(self):
        service = self.configure("here")
        source = {"status": "complete", "reading_mode": "public_subtitles", "authentication": "anonymous",
                  "source": {"url": self.target}}
        self.assertIsNotNone(service.enqueue_exploration(self.source, self.recipient, "finished", source))
        service.configure(self.source, self.recipient, ("off",))
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()
        self.bridge.recommend_read_experiences.assert_not_awaited()

    async def test_exploration_push_drops_stale_interest_cancelled_schedule_and_pre_split_jobs(self):
        service = self.configure("here")
        source = {"status": "complete", "reading_mode": "public_subtitles", "authentication": "anonymous",
                  "source": {"url": self.target}}
        revision = self.store.save_plan("42", {"principal": self.recipient}, authorize=lambda: True, kind="owner")
        for mode in ("changed_interest", "legacy", "schedule_off"):
            with self.subTest(mode=mode):
                options = {"exploration_revision": revision} if mode == "schedule_off" else {}
                self.assertIsNotNone(service.enqueue_exploration(self.source, self.recipient, mode, source, **options))
                if mode == "changed_interest":
                    self.tasks.settings()["external_interests"]["user"][self.recipient]["revision"] += 1
                elif mode == "schedule_off":
                    self.store.save_plan("42", None, authorize=lambda: True, kind="owner")
                else:
                    with self.store.transaction() as db:
                        db.execute("""UPDATE external_read_task
                                      SET payload=json_remove(payload,'$.recommendation.owner_interest_revision')
                                      WHERE state='queued'""")
                self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()
        self.bridge.recommend_read_experiences.assert_not_awaited()

    async def test_exploration_bili_dm_defers_before_claim_and_sends_distinct_videos_at_configured_gap(self):
        profile = self.root / "bili-profile"
        traffic = profile / ".bili-ai" / "traffic-state.json"
        traffic.parent.mkdir(parents=True)
        config = profile / "dsh" / "bili-whale.config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"risk": {"dmGapSec": 75}}), encoding="utf-8")
        self.enterContext(patch.dict("os.environ", {"FFA_BILI_WHALE_PROFILE_DIR": str(profile)}))
        submitted = []

        def traffic_write(stamp):
            traffic.write_text(json.dumps({"accounts": {"earlier": {"lastWrite": (stamp - 300) * 1000},
                                                         "most-recent": {"lastWrite": stamp * 1000}}}),
                               encoding="utf-8")

        async def dispatch(runtime, message, recipient, token, channel, *, authorize):
            self.assertTrue(authorize())
            offer = self.store.share_offer(token, recipient, scheduled_channel=channel)
            submitted.append((self.now, offer["target"]))
            traffic_write(self.now)
            return "submitted"

        service = self.configure("bilibili_dm", dispatch=dispatch)
        service.configure(self.source, self.recipient,
                          ("at", "Asia/Taipei", "09:30", "2026-12-09T12:00:00+08:00", "bilibili_dm", "3"))
        traffic_write(self.now - 5)
        self.assertEqual(whale_private_send_delay(self.now, profile), 70)
        video_ids = ("BV11TCgz8EFb", "BV19RkDzdERE", "BV15ey8zqEiS")
        for native_id in video_ids:
            candidate = self.partial_candidate()
            candidate["source"].update(native_id=native_id, url=f"https://www.bilibili.com/video/{native_id}")
            self.assertIsNotNone(service.enqueue_exploration_candidate(
                self.source, self.recipient, native_id, candidate, interest_revision=1, exploration_revision=None))
        for _ in video_ids:
            self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.assertEqual(submitted, [])
        self.assertFalse(self.store.recommendation_exclusions(self.recipient))
        self.now += 70
        for step in range(3):
            for _ in range(3 - step):
                self.assertTrue(await self.tasks.scheduler.executor.run_once())
            self.assertEqual(len(submitted), step + 1)
            self.now += 75
        self.assertEqual({url.rsplit("/", 1)[1] for _, url in submitted}, set(video_ids))
        self.assertEqual(submitted[-1][0] - submitted[0][0], 150)

    async def test_timed_recommendation_unknown_bili_route_never_falls_back_or_retries(self):
        selected = []

        async def dispatch(runtime, message, recipient, token, channel, *, authorize):
            self.assertIs(runtime, self.runtime)
            self.assertEqual((message.sender, message.conversation, recipient),
                             (self.qq_actor, self.qq_room, self.recipient))
            self.assertEqual(channel, "bilibili_mention")
            self.assertTrue(authorize())
            self.assertIsNone(self.store.share_offer(token, recipient))
            self.assertIsNone(self.store.share_offer(token, "different-person", scheduled_channel=channel))
            self.assertIsNone(self.store.share_offer(token, recipient, scheduled_channel="bilibili_dm"))
            offer = self.store.share_offer(token, recipient, scheduled_channel=channel)
            self.assertEqual(offer["target"], self.target)
            self.assertNotIn("分享这条", offer["delivery_text"])
            self.assertIn("真实摘要", offer["delivery_text"])
            self.assertNotIn("依据公开字幕", offer["delivery_text"])
            self.assertTrue(offer["delivery_text"].endswith(self.target))
            self.assertLessEqual(len(offer["delivery_text"].encode("utf-16-le")), 600)
            self.assertFalse(self.store.claim_share(token, recipient, channel, "receiver"))
            self.assertTrue(self.store.claim_share(token, recipient, channel, "receiver", scheduled=True))
            selected.append(token)
            return "unknown"

        service = self.configure("bilibili_mention", dispatch=dispatch)
        dynamic = ("https://www.bilibili.com/opus/1278682442032480294", "动态跳过", SimpleNamespace())
        self.proof.synopsis = "🧪真实摘要" * 120
        self.bridge.recommend_read_experiences.return_value = [dynamic, (self.target, "🧪标题" * 120, self.proof)]
        self.now += 15
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_not_awaited()
        self.assertEqual(len(selected), 1)
        self.assertTrue(self.store.recommendation_day_reserved(self.recipient, "2026-12-08"))
        self.assertIsNone(self.store.latest_share_token(self.recipient))
        self.assertEqual(self.store.latest_share_token(self.recipient, pending_channel="bilibili_mention"), selected[0])

    async def test_timed_configuration_has_no_late_backfill_and_handles_dst(self):
        service = self.configure("here")
        self.now += 315
        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        zone = ZoneInfo("America/New_York")
        self.now = datetime(2026, 3, 8, 3, 0, tzinfo=zone).timestamp()
        self.assertFalse(service._window({"timezone": zone.key, "at": "02:30", "expires": self.now + 3600})[1])
        first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        repeated = {"timezone": zone.key, "at": "01:30", "expires": first.timestamp() + 7200}
        self.now = first.timestamp()
        self.assertTrue(service._window(repeated)[1])
        self.now = first.replace(fold=1).timestamp()
        self.assertFalse(service._window(repeated)[1])

    async def test_window_dm_spreads_distinct_targets_and_keeps_unknown_reservation(self):
        selected = []
        other = "https://www.bilibili.com/video/BV1i24P6rEmt"
        other_proof = SimpleNamespace(**{**vars(self.proof), "source_ref": other})
        candidates = ((self.target, "测试视频", self.proof), (other, "第二个视频", other_proof))

        async def discover(bot, topics, *, excluded_targets):
            return tuple(item for item in candidates if item[0] not in excluded_targets)

        async def dispatch(_runtime, message, recipient, token, channel, *, authorize):
            self.assertTrue(authorize())
            self.assertEqual((message.sender, recipient, channel), (self.qq_actor, self.recipient, "bilibili_dm"))
            offer = self.store.share_offer(token, recipient, scheduled_channel=channel)
            selected.append(offer["target"])
            return "unknown" if len(selected) == 1 else "submitted"

        self.bridge.recommend_read_experiences.side_effect = discover
        service = ScheduledRecommendations(self.tasks, self.bridge, lambda *_: True, dispatch_external=dispatch)
        self.tasks.recommendations = service
        args = ("on", "Asia/Taipei", "09:30", "09:34", "permanent", "bilibili_dm", "2")
        config = service.configure(self.source, self.recipient, args)["config"]
        self.assertEqual((config["quota"], config["channel"]), (2, "bilibili_dm"))
        self.now += 15
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.now += 60
        service.configure(self.source, self.recipient, args)
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.assertEqual(selected, [self.target])
        self.now += 60
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.assertEqual(selected, [self.target, other])
        self.assertTrue(self.store.recommendation_day_reserved(self.recipient, "2026-12-08", quota=2))
        self.runtime.send.assert_not_awaited()

    async def test_fixed_quota_fits_five_minutes_and_does_not_backfill_slots(self):
        service = self.configure("here")
        args = ("at", "Asia/Taipei", "09:30", "permanent", "here")
        config = service.configure(self.source, self.recipient, (*args, "11"))["config"]
        starts = self.now + 15
        for slot in range(10):
            self.now = starts + (slot * 30) + 1
            _, active, stop, current_slot, slot_start = service._window(config)
            self.assertTrue(active)
            self.assertEqual((current_slot, slot_start, stop), (slot, starts + slot * 30, starts + (slot + 1) * 30))
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())
        self.now = starts + 300
        service.enqueue()
        self.assertFalse(await self.tasks.scheduler.executor.run_once())

    async def test_legacy_plan_and_queued_seed_keep_default_delivery(self):
        service = self.configure("here")
        original = dict(self.store.recommendation_plans(self.recipient)[self.recipient]["config"])
        original.pop("quota")
        original.pop("channel")
        self.store.set_recommendation_plan(self.recipient, original, authorize=lambda: True)
        revision = self.store.recommendation_plans(self.recipient)[self.recipient]["revision"]
        day = "2026-12-08"
        dedupe = key("recommendation", self.recipient, day, revision)
        seed = {"room": self.qq_room.storage_key, "sender": self.qq_actor.subject,
                "message": dedupe, "principal": self.recipient,
                "recommendation": {"day": day, "revision": revision, "bot": "42", "channel": "here",
                                   "room": self.qq_room.storage_key, "sender": self.qq_actor.subject}}
        self.now += 15
        self.store.submit(self.tasks.namespace(self.source, self.recipient), dedupe, seed,
                          priority=3, expires=self.now + 300)
        service.enqueue()
        self.assertTrue(await self.tasks.scheduler.executor.run_once())
        self.runtime.send.assert_awaited_once()
        self.assertTrue(self.store.recommendation_day_reserved(self.recipient, day))

    def test_daily_quota_schema_requires_explicit_conversion_and_preserves_existing_reservations(self):
        from contextlib import closing

        path = self.root / "legacy.db"
        day = "2026-12-08"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE external_recommendation_day (
                recipient TEXT NOT NULL, local_day TEXT NOT NULL, token TEXT NOT NULL, reserved REAL NOT NULL,
                PRIMARY KEY(recipient, local_day)
            )""")
            db.execute("INSERT INTO external_recommendation_day VALUES (?, ?, ?, ?)",
                       (self.recipient, day, "legacy", self.now - 60))
        with self.assertRaisesRegex(ValueError, "explicit offline conversion"):
            TaskStore(path, clock=lambda: self.now)
        from fat_fish_management.queue_upgrade import convert_task_database
        convert_task_database(path)
        store = TaskStore(path, clock=lambda: self.now)
        self.assertTrue(store.recommendation_day_reserved(self.recipient, day))
        self.assertFalse(store.recommendation_day_reserved(self.recipient, day, quota=2))
        self.assertIsNotNone(store.claim_recommendation(self.recipient, self.target, day, quota=2, slot_start=self.now))
        self.assertTrue(store.recommendation_day_reserved(self.recipient, day, quota=3, slot_start=self.now))
        self.assertTrue(store.recommendation_day_reserved(self.recipient, "2026-12-09", quota=2))
        self.assertIsNone(store.claim_recommendation(self.recipient, "different", "2026-12-09", quota=2))

    async def test_scheduled_dm_verifies_exact_body_without_relaxing_manual_offer_gate(self):
        store = TaskStore(self.root / "dm.sqlite3")
        token = store.claim_recommendation(self.recipient, self.target, "2026-12-08")
        proof = {"source": "approved"}
        body = "已读内容推荐\n公开字幕概括\n" + self.target
        self.assertTrue(store.stage_scheduled_share(
            self.recipient, self.target, token, "bilibili_dm", proof, delivery_text=body))
        self.assertIsNone(store.share_offer(token, self.recipient))
        offer = store.share_offer(token, self.recipient, scheduled_channel="bilibili_dm")

        async def reply(peer, content, authorize):
            self.assertTrue(await authorize())
            self.assertEqual((peer, content), ("actual-recipient", body))
            return "123", store.clock()

        dispatch = ShareDispatch(self.runtime, store)
        publisher = SimpleNamespace(reply=AsyncMock(side_effect=reply))
        reader = SimpleNamespace(verify_reply=AsyncMock(return_value=True))
        result = await dispatch.bilibili_dm(
            token, self.recipient, Admission(authenticated=True, owner=True), offer, "actual-recipient",
            authorize=lambda: True, publisher=publisher, reader=reader, scheduled=True,
        )
        self.assertEqual(result, "submitted")
        self.assertEqual(reader.verify_reply.await_args.args[:3], ("actual-recipient", "123", body))
        store.settle_recommendation(self.recipient, self.target, token, submitted=True, share_evidence=proof)
        self.assertEqual(store.share_offer(token, self.recipient)["target"], self.target)
