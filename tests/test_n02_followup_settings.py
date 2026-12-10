from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from zoneinfo import ZoneInfo

from fat_fish.external_platform.dsh_bili_settings import SettingsRequest, desktop_values
from fat_fish.external_platform.interaction_settings import InteractionSettings
from fat_fish.external_platform.policy import Admission
from fat_fish.integrations.bili_chat_video import video_focus
from fat_fish.integrations.bilibili_read import project_danmaku
from fat_fish.persona.chat_settings import ChatSettings
from fat_fish.tasks.daily_summaries import DailySummaries


class FollowupSettingsTests(unittest.TestCase):
    def test_legacy_interaction_row_migrates_and_mode_changes_invalidate_revision(self):
        owner = Admission(authenticated=True, owner=True)
        with TemporaryDirectory() as root:
            path = Path(root) / "policy.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE interaction_policy (id INTEGER PRIMARY KEY, enabled INTEGER, revision INTEGER)")
                db.execute("INSERT INTO interaction_policy VALUES (1, 1, 5)")
            settings = InteractionSettings(path)
            self.assertEqual(settings.apply(owner).mode, "restricted")
            self.assertEqual(settings.apply(owner, "full", source={"since": 20}).revision, 6)
            self.assertEqual(settings.source(6), {"since": 20})
            self.assertEqual(settings.apply(owner, "full").revision, 6)
            with self.assertRaises(PermissionError):
                settings.apply(Admission(authenticated=True), "off")
            self.assertEqual(settings.apply(owner, "off").revision, 7)
            self.assertIsNone(settings.source(7))

    def test_shared_interests_learn_from_distinct_readings_without_changing_user_topics(self):
        with TemporaryDirectory() as root:
            settings = ChatSettings(Path(root) / "chat.json")
            def change(kind, subject, action, topic=""):
                return settings.configure_external_interest(kind, subject, action, topic, source="settings", authorize=lambda: True)

            change("user", "owner", "add", "手工")
            change("user", "owner", "on")
            change("bot", "42", "on")
            revision = change("bot", "42", "learn-on")["revision"]
            for source in ("https://example.com/one", "https://example.com/one"):
                settings.learn_assistant_interests("42", source, ("动画",), authorize=lambda: True)
            self.assertEqual(settings.external_interest_topics("bot", "99", purpose="exploration"), ())
            settings.learn_assistant_interests("42", "https://example.com/two", ("动画",), authorize=lambda: True)
            self.assertEqual(settings.external_interest_topics("bot", "99", purpose="exploration"), ("动画",))
            self.assertEqual(settings.external_interest_topics("user", "owner", purpose="recommendation"), ("手工",))
            self.assertEqual(change("bot", "42", "list")["revision"], revision)
            change("bot", "42", "remove", "动画")
            for source in ("https://example.com/three", "https://example.com/four"):
                settings.learn_assistant_interests("42", source, ("动画",), authorize=lambda: True)
            self.assertEqual(settings.external_interest_topics("bot", "99", purpose="exploration"), ())

    def test_weekly_summary_evidence_uses_local_calendar_across_dst(self):
        zone = ZoneInfo("America/New_York")
        stamp = datetime(2025, 3, 10, 21, 2, tzinfo=zone).timestamp()
        policy = {"timezone": zone.key, "expires": stamp + 600,
                  "schedule": {"interval_days": 7, "starts": "21:00", "stops": "21:05", "anchor": "2025-03-03"}}
        _, evidence_start, _, start, _ = DailySummaries._window(policy, stamp)
        self.assertEqual(datetime.fromtimestamp(evidence_start, zone).isoformat(), "2025-03-03T21:00:00-05:00")
        self.assertEqual(start - evidence_start, 7 * 86400 - 3600)

    def test_permanent_grant_is_distinct_from_dated_policy_limit(self):
        from fat_fish.external_platform.authorization_expiry import PERMANENT_EXPIRY, format_expiry, parse_expiry

        now = datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp()
        self.assertEqual(parse_expiry("永久有效", now, max_days=31), PERMANENT_EXPIRY)
        self.assertEqual(format_expiry(parse_expiry("permanent", now)), "永久有效")
        with self.assertRaises(ValueError):
            parse_expiry("2026-03-01T00:00:00+00:00", now, max_days=31)
        with self.assertRaises(ValueError):
            parse_expiry("2026-01-04T00:00:00", now)

    def test_desktop_owner_can_edit_other_platform_group_admission(self):
        from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
        from fat_fish.core.identity import IdentityDirectory

        with TemporaryDirectory() as root:
            directory = IdentityDirectory(Path(root) / "identity.db")
            owner = Account(ProviderId("qq", "main"), "owner")
            directory.confirm_owner_challenge(owner, directory.issue_owner_challenge(owner))
            address = ProviderId("lark", "workspace")
            group = Conversation(address, "bot", ChatKind.GROUP, "group", "group")
            with self.assertRaises(ValueError):
                directory.change_room_admission(owner, group, grant=True)
            directory.change_room_admission(owner, group, grant=True, desktop_owner=True)
            self.assertEqual(directory.rooms_for_admin(owner, provider=address), ["group"])
            directory.change_room_admission(owner, group, grant=False, desktop_owner=True)
            self.assertEqual(directory.rooms_for_admin(owner, provider=address), [])

    def test_desktop_chat_action_reuses_global_command(self):
        request = SettingsRequest.parse({"id": "1" * 32, "section": "chat", "action": "web-on",
                                         "created_at": time.time(), "values": []})
        self.assertEqual(request.command, ("webresearch", "global", "on"))

    def test_desktop_reply_policy_keeps_named_user_quota_distinct_from_author_uids(self):
        request = {"id": "2" * 32, "section": "reply-policy", "action": "save", "created_at": time.time()}
        authors = [str(uid) for uid in range(40, 70)]
        configured = SettingsRequest.parse({**request, "values": ["3", "users=100", *authors]})
        self.assertEqual(configured.command, ("reply-policy", "save", "3", "users=100", *authors))
        old = SettingsRequest.parse({**request, "values": ["3", "100"]})
        self.assertEqual(old.command, ("reply-policy", "save", "3", "100"))
        with self.assertRaises(ValueError):
            SettingsRequest.parse({**request, "values": ["3", "users=100", *authors, "200"]})

    def test_desktop_no_longer_accepts_individual_bilibili_access_actions(self):
        request = {"id": "3" * 32, "section": "access", "created_at": time.time(), "values": ["42"]}
        for action in ("refresh", "grant-read", "grant-dm", "grant-recommend", "revoke"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                SettingsRequest.parse({**request, "action": action})

    def test_desktop_exploration_forwards_limits_and_named_options(self):
        window = ["Asia/Taipei", "00:00", "24:00", "2026-12-31T20:30"]
        request = {"id": "1" * 32, "section": "schedule", "action": "on", "created_at": time.time()}
        for limits in ([], ["2"], ["2", "3"], ["5", "1"]):
            with self.subTest(limits=limits):
                result = SettingsRequest.parse({**request, "values": [*window, *limits]})
                self.assertEqual(result.command, ("schedule", "on", *window[1:3], *limits, "tz=Asia/Taipei", "until=2026-12-31T20:30:00+08:00"))
        with self.assertRaises(ValueError):
            SettingsRequest.parse({**request, "values": [*window, "2", "3", "bilibili_dm"]})

    def test_desktop_exploration_limits_default_and_read_back_without_account_metadata(self):
        def schedule(entry):
            return desktop_values(interests={}, interaction=False, exploration=entry,
                                  recommendation=None, daily=None, watch=None, now=1)["schedule"]

        self.assertEqual(schedule(None), {"enabled": False, "permanent": False, "quota": 1, "videos_per_run": 3})
        config = {"quota": 7, "expires": 100, "bot": "private-fixture", "timezone": "Asia/Taipei"}
        self.assertEqual(schedule({"enabled": True, "config": config}),
                         {"enabled": True, "permanent": False, "quota": 7, "videos_per_run": 3,
                          "expires": 100, "timezone": "Asia/Taipei"})
        interim = schedule({"enabled": True, "config": {**config, "quota": 3, "attempt_quota": 5}})
        self.assertEqual((interim["quota"], interim["videos_per_run"]), (5, 3))
        self.assertNotIn("attempt_quota", interim)
        current = schedule({"enabled": True, "config": {**config, "videos_per_run": 1}})
        self.assertEqual((current["quota"], current["videos_per_run"]), (7, 1))

    def test_desktop_owner_exploration_is_separate_from_assistant_and_recommendation(self):
        request = {"id": "1" * 32, "section": "owner-exploration", "created_at": time.time()}
        values = ["Asia/Taipei", "00:00", "24:00", "2026-12-31T20:30", "4", "2"]
        owner = SettingsRequest.parse({**request, "action": "on", "values": values})
        self.assertEqual(owner.command,
                         ("schedule", "owner", "on", *values[1:3], "4", "2", "tz=Asia/Taipei", "until=2026-12-31T20:30:00+08:00"))
        disabled = SettingsRequest.parse({**request, "action": "off", "values": []})
        self.assertEqual(disabled.command, ("schedule", "owner", "off"))
        defaults = desktop_values(interests={}, interaction=False, exploration=None,
                                  recommendation=None, daily=None, watch=None, now=1)
        self.assertEqual(defaults["owner-exploration"], {"enabled": False, "permanent": False,
                                                        "quota": 2, "videos_per_run": 3})
        saved = desktop_values(interests={}, interaction=False, exploration=None,
                               owner_exploration={"enabled": False, "config": {"quota": 4, "videos_per_run": 2}},
                               recommendation={"config": {"expires": 10}}, daily=None, watch=None, now=1)
        self.assertEqual((saved["schedule"]["quota"], saved["owner-exploration"]["quota"]), (1, 4))
        self.assertFalse(saved["owner-exploration"]["enabled"])
        self.assertTrue(saved["recommend"]["enabled"])

    def test_daily_recommendation_uses_one_switch_and_current_exploration_plan(self):
        request = {"id": "1" * 32, "section": "daily-recommendation", "created_at": time.time()}
        options = ["Asia/Taipei", "00:00", "24:00", "permanent", "2", "3", "bilibili_dm", "42"]
        opened = SettingsRequest.parse({**request, "action": "on", "values": options})
        self.assertEqual(opened.command, ("daily-recommendation", "on", "00:00", "24:00", "2", "3", "bili_dm", "42",
                                          "tz=Asia/Taipei", "until=permanent"))
        closed = SettingsRequest.parse({**request, "action": "off", "values": []})
        self.assertEqual(closed.command, ("daily-recommendation", "off"))
        owner = {"enabled": True, "revision": 3, "config": {
            "unified": True, "expires": 10, "channel": "bilibili_dm", "send_quota": 42, "quota": 2, "videos_per_run": 3}}
        for revision in (2, 3):
            rec = {"config": {"expires": 10, "trigger": "exploration", "owner_schedule_revision": revision}}
            props = desktop_values(interests={}, interaction=False, exploration=None, owner_exploration=owner,
                                   recommendation=rec, daily=None, watch=None, now=1)
            row = props["daily-recommendation"]
            self.assertEqual(row["enabled"], revision == 3)
            self.assertFalse(row["legacy_active"])
            self.assertEqual((row["channel"], row["quota"], row["videos_per_run"], row["send_quota"]),
                             ("bilibili_dm", 2, 3, 42))

        legacy = desktop_values(interests={}, interaction=False, exploration=None,
                                recommendation={"config": {"expires": 10}}, daily=None, watch=None, now=1)
        self.assertTrue(legacy["daily-recommendation"]["legacy_active"])
        self.assertFalse(legacy["daily-recommendation"]["enabled"])

    def test_danmaku_hotspots_count_full_accessible_snapshot_only_when_requested(self):
        ordinary = {"cid": "5", "xml": "<i>" + "<d p='16,1'>你好</d>" * 52 + "<d p='31,1'>弹幕</d></i>"}
        self.assertNotIn("hotspots", project_danmaku(ordinary, "5", 40))
        result = project_danmaku(ordinary, "5", 40, hotspots=True)
        self.assertEqual(result["hotspots"][0],
                         {"start_seconds": 30, "end_seconds": 40, "count": 1, "effective_count": 1})
        self.assertEqual(result["hotspots"][1]["count"], 52)
        self.assertEqual(result["hotspots"][1]["effective_count"], 0)
        self.assertEqual(len(result["items"]), 50)
        fields, part = video_focus("分析第2P的弹幕热区，不看评论")
        self.assertEqual(part, 2)
        self.assertEqual(fields, {"danmaku", "hotspots"})


class FollowupInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_requested_video_waits_for_exact_indexed_card_before_drafting(self):
        import json
        from os import environ
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        with TemporaryDirectory() as root, patch.dict(environ, {"FFA_BILI_BOT_UID": "42"}):
            address = ProviderId("qq", "fixture")
            message = MessageEvent(Conversation(address, "bot", ChatKind.PRIVATE, "owner", "owner"),
                                   Account(address, "owner"), "reading", 0, "")
            admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
            runtime = SimpleNamespace(authorize=lambda _: admission)
            indexed = AsyncMock(side_effect=[False, True, True, True])
            comments = SimpleNamespace(revision=lambda: 7, target_allowed=lambda author: author == "42",
                                       submit=AsyncMock(return_value={"state": "succeeded"}))
            draft = AsyncMock(return_value="最后一个画面很有趣。")
            tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}},
                                   card_indexed=indexed, autonomous_comments=comments,
                                   summarizer=SimpleNamespace(suggest_comment=draft))
            target = "https://www.bilibili.com/video/BV11TCgz8EFb"
            await tasks.requested_card(message, "principal", target, "event-bound")
            lease = tasks.store.claim(60, worker="fixture")
            self.assertIsNotNone(lease)
            evidence = {"status": "complete", "authentication": "anonymous", "source": {"url": target},
                        "metadata": {"author_id": "42"}, "text": "公开视频"}
            read = AsyncMock(return_value=json.dumps(evidence))
            with patch("fat_fish.integrations.bilibili_read.read_target", read):
                waiting = await tasks._slice(lease)
                self.assertEqual(waiting.resume_after, 5)
                read.assert_not_awaited()
                self.assertEqual(indexed.await_args.args[3], "event-bound")
                prepared = await tasks._slice(lease)
                self.assertEqual(prepared.document["card_comment"], "event-bound")
                self.assertEqual(prepared.document["suggest_comment"]["origin"], "requested_card")
                draft.assert_not_awaited()

    async def test_account_notification_accepts_only_verified_target_coordinates(self):
        import json
        from time import time
        from unittest.mock import AsyncMock, patch

        from fat_fish.external_platform.bili_reply_candidates import verify_account_notice

        target = "https://www.bilibili.com/video/BV11TCgz8EFb"
        notice = {"uri": target + "/#reply52", "oid": "11", "type": 1,
                  "reply": "52", "root": "0", "author": "41", "time": int(time())}
        public = {"source": {"url": target}, "authentication": "anonymous",
                  "metadata": {"aid": "11", "author_id": "42"}}
        check = AsyncMock(return_value={"comment_id": "52", "trigger": "verified_mention"})
        with patch("fat_fish.external_platform.bili_reply_candidates.read_target",
                   AsyncMock(return_value=json.dumps(public))), patch(
            "fat_fish.external_platform.bili_reply_candidates._reply_publisher", return_value=object(),
        ), patch("fat_fish.external_platform.bili_reply_candidates._verified_candidate", check):
            self.assertIsNone(await verify_account_notice({**notice, "oid": "12"}))
            check.assert_not_awaited()
            proof = await verify_account_notice(notice)
            self.assertEqual(proof["target"], target)
            self.assertEqual(proof["candidate"]["comment_id"], "52")
