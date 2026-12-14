import json
import tempfile
import unittest
from pathlib import Path

from fat_fish.commands.usage_mode import read_mode, set_mode, render, system_text
from fat_fish.persona.chat_settings import ChatSettings, feature_enabled
from fat_fish.permissions.native_plugins import load_grants
from fat_fish.communication.model import Account, Conversation, ChatKind
import test_communication as fixture


class ModeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory
    event = fixture.VerifiedIdentityTests.event

    async def test_owner_and_help(self):
        owner = Account(fixture.QQ, "31")
        other = Account(fixture.QQ, "32")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(other)
        self.ids.provision(owner, other, fixture.Role.MEMBER)
        async def say(text, account=owner):
            return (await self.event(account, text)).sent[0]
        self.assertIn("主人", await say("/mode daily", other))
        self.assertIn("开发者", await say("/mode"))
        self.assertNotIn("【系统】", await say("/mode daily"))
        self.assertLessEqual(len((await say("/help")).splitlines()), 6)
        self.assertIn("/whitelist", await say("/help all"))
        self.assertNotIn("【系统】", await say("/whitelist list"))
        self.assertIn("开启", await say("/naturalcommand"))
        self.assertIn("【系统】", await say("/mode developer"))
        self.assertIn("/whitelist", await say("/help"))

    def test_explicit_preferences(self):
        path = self.gateway.chat_settings.path
        set_mode(path.parent, "daily")
        settings = ChatSettings(path)
        self.assertTrue(feature_enabled(settings.read(), "naturalcommand", "a"))
        settings.save({"global_features": {"naturalcommand": False}})
        self.assertFalse(feature_enabled(settings.read(), "naturalcommand", "a"))
        settings.save({"naturalcommand":{"a":False}})
        self.assertFalse(feature_enabled(settings.read(), "naturalcommand", "a"))
        self.assertEqual(render("【系统】用户原文", "daily"), "【系统】用户原文")
        self.assertEqual(render(system_text("请确认"), "daily"), "请确认")
        self.assertEqual(render(system_text("请确认"), "developer"), "【系统】请确认")

    def test_market_grants(self):
        room = Conversation(fixture.QQ, "900", ChatKind.GROUP, "42", "42")
        path = self.gateway.path.with_name("ffa-native-plugins.json")
        digest = "a" * 64
        path.with_name("plugin-inventory.json").write_text(json.dumps(
            {"schema":1, "plugins":{"demo":{"sha256":digest}}}))
        grant = load_grants(path, room)["demo"]
        self.assertNotIn("admin", grant)
        self.assertNotIn("participate", grant)
        path.write_text(json.dumps({"plugins":{"demo":[dict(grant, plugin_sha256="b"*64)]}}))
        self.assertEqual(load_grants(path, room), {})
        path.write_text(json.dumps({"plugins":{"demo":[]}}))
        self.assertEqual(load_grants(path, room), {})
