import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox, SettingsRequest


class DesktopSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "ffa-dsh-bili-settings"
        self.root.mkdir(mode=0o700)
        self.box = BiliSettingsMailbox(self.root)

    def request(self, section, action, values):
        data = {"id": "a" * 32, "section": section, "action": action, "values": values, "created_at": time.time()}
        self.box.request.write_text(json.dumps(data), encoding="utf-8")
        return data

    def test_routes_only_settings_to_core_commands(self):
        self.request("recommend", "at", ["Asia/Taipei", "21:00", "2026-12-09T00:00:00+08:00", "bilibili_dm"])
        request = self.box.claim()
        self.assertEqual(request.command, ("recommend", "at", "Asia/Taipei", "21:00",
                                           "2026-12-09T00:00:00+08:00", "bilibili_dm"))
        self.box.finish(request, True, "设置已更新")
        self.assertEqual(json.loads((self.root / "result.json").read_bytes())["id"], "a" * 32)
        self.assertFalse(self.box.processing.exists())
        for forbidden in (("publish", "send", []), ("access", "grant-dm", ["x"]), ("mine", "add", ["a\n/send"])):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                SettingsRequest.parse(self.request(*forbidden))

    def test_browser_dates_are_interpreted_in_selected_zone(self):
        data = self.request("recommend", "at", ["America/New_York", "21:00", "2027-01-02T18:30", "bilibili_dm"])
        self.assertEqual(SettingsRequest.parse(data).command[4], "2027-01-02T18:30:00-05:00")
        data["values"][2] = "2027-03-14T02:30"
        with self.assertRaisesRegex(ValueError, "authorization time"):
            SettingsRequest.parse(data)

    def test_desktop_values_preserve_schedule_modes_and_exclude_private_routing(self):
        from fat_fish.external_platform.dsh_bili_settings import desktop_values

        scope = {"room": "internal room", "sender": "internal sender", "starts": "08:20",
                 "stops": "09:55", "expires": 2000, "timezone": "Europe/Paris"}
        value = desktop_values(
            interests={"mine": {"enabled": False, "topics": {"漫画": {"source": "internal event"}}}},
            interaction=False, exploration={"enabled": True, "config": scope},
            recommendation={"config": {**scope, "at": "08:20", "channel": "bilibili_dm"}},
            daily={"enabled": True, "schedule": {**scope, "mode": "at"}, "expires": 2000, "timezone": "Europe/Paris"},
            watch={"config": {**scope, "targets": [{"target": "https://www.bilibili.com/opus/123", "oid": "internal"}]}},
            now=1000,
        )
        self.assertEqual(value["mine"], {"enabled": False, "topics": ["漫画"]})
        self.assertEqual(value["schedule"]["stops"], "09:55")
        self.assertEqual(value["recommend"]["channel"], "bilibili_dm")
        self.assertEqual(value["policy"]["mode"], "at")
        self.assertEqual(value["reply-watch"]["targets"], ["https://www.bilibili.com/opus/123"])
        self.assertNotIn("internal", json.dumps(value))

    def test_command_queued_for_an_offline_instance_expires_without_replay(self):
        data = self.request("interaction", "on", [])
        data["created_at"] -= 31
        self.box.request.write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(self.box.claim())
        receipt = json.loads((self.root / "result.json").read_bytes())
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["id"], "a" * 32)
        self.assertIn("过期", receipt["message"])

    def test_uncertain_crash_claim_is_never_reexecuted(self):
        self.request("interaction", "off", [])
        self.assertIsNotNone(self.box.claim())
        self.assertTrue(self.box.processing.exists())
        self.assertIsNone(self.box.claim())
        self.assertFalse(self.box.processing.exists())
        self.assertIn("结果未知", json.loads((self.root / "result.json").read_bytes())["message"])

    def test_readonly_inventory_and_direct_messages_are_separate(self):
        status = {"recommend": "关闭"}
        features = {"私信": True}
        self.box.state(status, features)
        self.assertEqual(json.loads((self.root / "state.json").read_bytes()), {"status": status, "features": features})
        data = {"id": "a" * 32, "section": "access", "action": "grant-dm", "values": ["123"], "created_at": time.time()}
        self.assertEqual(SettingsRequest.parse(data).command, ("access", "123", "grant-dm"))

class DesktopOwnerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_unique_verified_qq_owner_before_any_message(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from fat_fish.communication.model import Account, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        private = Path(self.enterContext(TemporaryDirectory()))
        gateway = PlatformGateway(private=private)
        address = ProviderId("qq", "fixture")
        owner = Account(address, "555")
        admission = SimpleNamespace(principal_id="owner", role=Role.OWNER)
        refreshed = set()

        async def refresh(account, room, identities):
            self.assertEqual((account, room.peer, room.thread), (owner, "555", "555"))
            refreshed.add(room.storage_key)

        slot = SimpleNamespace(enabled=True, provider=SimpleNamespace(bot="333", refresh_delivery_access=refresh))
        runtime = SimpleNamespace(
            identities=SimpleNamespace(owner_account=lambda: owner, principal_id=lambda _: "owner",
                                       accounts_for=lambda *_: (owner,)),
            connections={address: slot}, ready_for_push=AsyncMock(return_value=True),
            authorize=lambda event: admission if event.conversation.storage_key in refreshed else None,
        )
        message, result = await gateway._settings_owner_source(runtime, "request-1")
        self.assertEqual((message.sender, result), (owner, admission))
        self.assertEqual(message.message_id, "request-1")
        runtime.identities.accounts_for = lambda *_: (owner, Account(address, "777"))
        self.assertIsNone(await gateway._settings_owner_source(runtime, "request-2"))
