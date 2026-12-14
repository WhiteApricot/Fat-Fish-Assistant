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
        self.assertIn("【系统】", await say("/mode daily"))
        self.assertLessEqual(len((await say("/help")).splitlines()), 6)
        self.assertIn("/whitelist", await say("/help all"))
        self.assertIn("【系统】", await say("/whitelist list"))
        self.assertIn("开启", await say("/naturalcommand"))
        self.assertIn("【系统】", await say("/mode developer"))
        self.assertIn("/whitelist", await say("/help"))

    async def test_daily_natural_persona_only(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        set_mode(self.gateway.path.parent, "daily")
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=fixture.AsyncMock(return_value="已执行测试写入"))
        event = fixture.NativeEvent(sender=owner.subject, ident="daily-write", text="请执行测试操作")

        async def agent():
            turn = event.get_extra("_ffa_management_turn")
            result = await turn.call("sample", ["write"])
            self.assertEqual(result["delivery"], "persona_pending")
            self.assertFalse(event.sent)
            event.set_extra("_ffa_agent_finished", True)
            event.set_extra("_ffa_management_persona_text", "好呀，已经写好了！")

        await self.gateway.run(event, agent)
        self.assertEqual(event.sent, ["好呀，已经写好了！"])

    async def test_daily_preview_requires_delivery_and_empty_reply_has_fallback(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        set_mode(self.gateway.path.parent, "daily")
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=fixture.AsyncMock(return_value="请确认测试写入。"))
        for accepted in (False, True):
            event = fixture.NativeEvent(sender=owner.subject, ident=f"daily-preview-{accepted}", text="请执行测试操作")
            arm = fixture.Mock()
            if not accepted:
                event.send = fixture.AsyncMock(return_value=False)

            async def agent():
                await event.get_extra("_ffa_management_turn").call("sample", ["write"])
                event.set_extra("_ffa_arm_preview", arm)
                arm.assert_not_called()

            await self.gateway.run(event, agent)
            self.assertEqual(arm.call_count, int(accepted))
            if accepted:
                self.assertEqual(len(event.sent), 1)
                self.assertIn("确认测试写入", event.sent[0])
                self.assertNotIn("【系统】", event.sent[0])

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
