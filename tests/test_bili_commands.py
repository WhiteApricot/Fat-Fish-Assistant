from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fat_fish.commands.bili_schedule import delivery_channel, expand_schedule
from fat_fish.commands.command_help import platform_help
from fat_fish.commands.registry import Command, CommandRegistry, is_lookup, platform_name
from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.gateway.management_event import DesktopSettingEvent
from fat_fish.gateway.platform_gateway import PlatformGateway


class BiliScheduleCommandTests(unittest.TestCase):
    now = datetime.fromisoformat("2026-12-10T17:00:00+08:00").timestamp()

    def test_defaults_and_delivery_channels(self):
        with patch.dict("os.environ", {"TZ": "Asia/Taipei"}):
            self.assertEqual(expand_schedule("schedule", ("on",), self.now),
                             ("on", "Asia/Taipei", "00:00", "24:00", "2026-12-17T09:00:00+00:00"))
            self.assertEqual(expand_schedule("daily-recommendation", ("on", "bili_mention", "12"), self.now),
                             ("on", "Asia/Taipei", "00:00", "24:00", "2026-12-17T09:00:00+00:00",
                              "2", "3", "bilibili_mention", "12"))
            self.assertEqual(expand_schedule("policy", ("at", "20:30", "highlight"), self.now),
                             ("at", "Asia/Taipei", "20:30", "2026-12-17T09:00:00+00:00", "highlight"))

    def test_named_timezone_and_expiry(self):
        self.assertEqual(expand_schedule("recommend", ("at", "20:00", "until=2026-12-15", "tz=Asia/Taipei",
                                                       "bili_dm"), self.now),
                         ("at", "Asia/Taipei", "20:00", "2026-12-15T23:59:59+08:00", "bilibili_dm"))
        for args in (("on", "tz=bad-zone"), ("on", "12:00", "tz=UTC"),
                     ("on", "12:00", "13:00", "until=7d", "until=permanent", "tz=UTC")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                expand_schedule("recommend", args, self.now)
        self.assertEqual(platform_name("bili"), "bilibili")
        self.assertEqual(delivery_channel("bili_dm"), "bilibili_dm")


class BiliHelpAndDesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = SimpleNamespace(role=Role.OWNER, room_moderator=False, principal_id="owner")
        self.message = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE))

    async def test_both_help_spellings_are_read_only_with_platform_stopped(self):
        expected = platform_help(True, self.owner, ("bili", "explore"), reminders=False, registry=CommandRegistry())
        with patch.dict("os.environ", {"FFA_BILI_RUNTIME_DISABLED": "1"}):
            actual = await PlatformGateway._bili_command(None, None, self.message, self.owner,
                                                         ("/bili", "explore", "help"), None)
        self.assertEqual(actual, expected)
        self.assertIn("/bili explore push", actual)
        self.assertTrue(is_lookup(Command("bili", ("explore", "help"))))
        self.assertNotIn("publish draft", platform_help(True, SimpleNamespace(role=Role.MEMBER, room_moderator=False),
                                                        ("bili", "publish"), reminders=False, registry=CommandRegistry()))

    async def test_desktop_recommendation_outcome_tracks_committed_business_result(self):
        tasks = SimpleNamespace(store=SimpleNamespace(clock=lambda: BiliScheduleCommandTests.now),
                                scheduler=SimpleNamespace(notify=Mock()),
                                configure_daily_recommendation=Mock(side_effect=[
                                    ValueError("Allow at least five minutes per exploration"), True, False,
                                ]))
        gateway = SimpleNamespace(_start_external_reads=lambda: tasks)
        with patch.dict("os.environ", {"FFA_BILI_RUNTIME_DISABLED": "0", "TZ": "UTC"}):
            for action, expected_code in (("on", "invalid_recommendation_policy"), ("on", "applied"), ("off", "applied")):
                event = DesktopSettingEvent()
                result = await PlatformGateway._bili_command(
                    gateway, None, self.message, self.owner, ("/bili", "daily-recommendation", action), event,
                )
                self.assertIn("每日推荐", result)
                if expected_code == "invalid_recommendation_policy":
                    self.assertIn("每轮探索至少要留五分钟", result)
                self.assertEqual(event.code, expected_code)
                self.assertEqual(event.applied, expected_code == "applied")
