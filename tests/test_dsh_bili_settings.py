import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox, SettingsRequest


class DesktopSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "ffa-dsh-bili-settings"
        self.root.mkdir(mode=0o700)
        self.box = BiliSettingsMailbox(self.root)

    def request(self, section, action, values):
        data = {"id": "a" * 32, "section": section, "action": action, "values": values}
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
        data = {"id": "a" * 32, "section": "access", "action": "grant-dm", "values": ["123"]}
        self.assertEqual(SettingsRequest.parse(data).command, ("access", "123", "grant-dm"))
