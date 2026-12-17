import json
import tempfile
import time
import unittest
from pathlib import Path

from fat_fish.commands.usage_mode import read_mode, set_mode, render, system_text
from fat_fish.persona.chat_settings import ChatSettings, LockedSetting, feature_enabled
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.permissions.native_plugins import load_grants
from fat_fish.communication.model import Account, Conversation, ChatKind
import test_communication as fixture


class ModeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory
    event = fixture.VerifiedIdentityTests.event

    async def test_daily_post_execution_failure_delivers_exactly_once(self):
        await self.check_daily_failure(self.providers[0])

    async def test_daily_post_execution_failure_qq(self):
        await self.check_daily_failure(fixture.QQ)

    async def check_daily_failure(self, provider):
        owner = Account(provider, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        set_mode(self.gateway.path.parent, "daily")
        name = "write" + provider.platform
        handler = fixture.AsyncMock(return_value="已执行测试写入。")
        self.gateway.commands.register(name, routes={"write": {1}}, help="/" + name + " write",
                                       authorize=lambda _: True, handle=handler)
        for number, failure in enumerate((TimeoutError, ConnectionError, RuntimeError, None)):
            event = fixture.NativeEvent("aiocqhttp" if provider == fixture.QQ else "lark", provider.instance,
                                        sender=owner.subject, ident=f"fallback-{name}-{number}", text="请执行测试操作")
            async def agent():
                result = await event.get_extra("_ffa_management_turn").call(name, ["write"])
                self.assertEqual(result["delivery"], "persona_pending")
                if failure:
                    raise failure()
                event.set_extra("_ffa_agent_finished", True)
            await self.gateway.run(event, agent)
            self.assertEqual(event.sent, ["【系统】已执行测试写入。"])
            self.assertEqual(handler.await_count, number + 1)

    async def test_daily_uncertain_delivery_is_not_retried(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        set_mode(self.gateway.path.parent, "daily")
        event = fixture.NativeEvent(sender=owner.subject, ident="uncertain", text="查长期记忆状态")
        event.send = fixture.AsyncMock(side_effect=TimeoutError())

        async def agent():
            await event.get_extra("_ffa_management_turn").call("memory", ["status"])
            event.set_extra("_ffa_agent_finished", True)
            event.set_extra("_ffa_management_persona_text", "已开启。")

        await self.gateway.run(event, agent)
        self.assertEqual(event.send.await_count, 1)

    async def test_worker_questions_and_approval_are_exact_in_both_modes(self):
        import uuid
        from unittest.mock import Mock, patch
        from fat_fish.communication.model import Capability
        from fat_fish.work.approvals import preview

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        room = Conversation(owner.provider, "900", ChatKind.PRIVATE, "31", "31")
        service = Mock()
        provider = self.runtime.connections[owner.provider].provider
        provider.capabilities = frozenset(Capability)
        for mode in ("daily", "developer"):
            set_mode(self.gateway.path.parent, mode)
            for state in ("waiting_input", "waiting_approval"):
                row = dict(role="owner", state=state, principal="principal", account="a", conversation=room.storage_key,
                           id=str(uuid.uuid4()), seq=1, action="agent.run",
                           origin=json.dumps(dict(natural=True, native_message_id="77")),
                           result=json.dumps(dict(request_id=str(uuid.uuid4()), digest="a" * 64,
                                                  expires_at=time.time() + 120, prompt="请选择文件 A 或 B？")))
                service.store.get.return_value = row
                with patch("fat_fish.work.delivery.resolve", return_value=(owner, room)):
                    await preview(service, self.runtime, Mock(), row)
                msg = provider.deliveries[-1][1]
                self.assertEqual(msg.reply_to, "77")
                self.assertTrue(msg.text.startswith("【系统】电脑任务"))
                self.assertIn("请选择文件 A 或 B？", msg.text)
                self.assertIn("/work answer" if state == "waiting_input" else "/confirm", msg.text)
        self.assertEqual(len(provider.deliveries), 4)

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

    async def test_daily_memory_status_after_explicit_disable(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        await self.event(owner, "/naturalcommand off")
        await self.event(owner, "/naturalcommand global off")
        await self.event(owner, "/mode daily")
        self.assertIn("始终开启", (await self.event(owner, "/naturalcommand off")).sent[0])
        event = fixture.NativeEvent(sender=owner.subject, ident="daily-memory", text="帮我查看当前长期记忆开关状态")

        async def agent():
            turn = event.get_extra("_ffa_management_turn")
            self.assertTrue(turn.available())
            result = await turn.call("memory", ["status"])
            self.assertEqual(result["delivery"], "persona_pending")
            self.assertIn("开启", result["receipt"])
            event.set_extra("_ffa_agent_finished", True)
            event.set_extra("_ffa_management_persona_text", "长期记忆已开启。")

        await self.gateway.run(event, agent)
        self.assertEqual(event.sent, ["长期记忆已开启。"])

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

    async def test_daily_blocks_commands_and_undo_without_overwriting_developer_settings(self):
        owner = Account(fixture.QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        async def say(text):
            return (await self.event(owner, text)).sent[0]
        await say("/naturalcommand off")
        await say("/naturalcommand on")
        before = self.gateway.chat_settings.path.read_bytes()
        await say("/mode daily")
        for command in ("/naturalcommand off", "/naturalcommand global off", "/naturalcommand global",
                        "/naturalcommand on", "/undo naturalcommand", "/help naturalcommand"):
            with self.subTest(command=command):
                self.assertIn("始终开启", await say(command))
        self.assertEqual(self.gateway.chat_settings.path.read_bytes(), before)
        await say("/mode developer")
        self.assertIn("已撤销", await say("/undo naturalcommand"))
        self.assertIn("关闭", await say("/naturalcommand"))

    async def test_desktop_natural_commands_use_effective_mode(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        principal = self.ids.principal_id(owner)
        async def change(action):
            request = SettingsRequest.parse({"id": "1" * 32, "section": "chat", "action": action,
                                             "created_at": time.time(), "values": []})
            return await self.gateway._desktop_local_setting(self.runtime, request, owner, principal, None)
        def status():
            return self.gateway._desktop_bili_values(principal, None)["chat"]["features"]
        self.assertIn("关闭", await change("commands-off"))
        self.assertFalse(status()["naturalcommand"])
        set_mode(self.gateway.path.parent, "daily")
        self.assertTrue(status()["naturalcommand"])
        self.assertIsInstance(await change("commands-off"), LockedSetting)
        self.assertIn("开启", await change("web-on"))
        self.assertTrue(status()["webresearch"])
        self.assertTrue(status()["naturalcommand"])
        set_mode(self.gateway.path.parent, "developer")
        self.assertFalse(status()["naturalcommand"])

    async def test_desktop_global_and_owner_switches_preserve_private_opt_out(self):
        owner = Account(fixture.QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        principal = self.ids.principal_id(owner)
        settings = self.gateway.chat_settings
        document = settings.read()
        document.update(global_features={"naturalcommand": False}, naturalcommand={principal: False, "other": False})
        settings.save(document)

        async def change(action):
            request = SettingsRequest.parse({"id": "1" * 32, "section": "chat", "action": action,
                                             "created_at": time.time(), "values": []})
            return await self.gateway._desktop_local_setting(self.runtime, request, owner, principal, None)

        def snapshot():
            return self.gateway._desktop_bili_values(principal, None)["chat"]

        set_mode(self.gateway.path.parent, "daily")
        self.assertTrue(snapshot()["features"]["naturalcommand"])
        self.assertEqual(snapshot()["commands"], {"global": False, "owner": False})
        self.assertIsInstance(await change("owner-commands-on"), LockedSetting)
        set_mode(self.gateway.path.parent, "developer")
        with self.assertRaises(ValueError):
            await change("owner-commands-on")
        await change("commands-on")
        self.assertEqual(snapshot()["commands"], {"global": True, "owner": False})
        self.assertFalse(feature_enabled(settings.read(), "naturalcommand", principal))
        await change("owner-commands-on")
        self.assertEqual(snapshot()["commands"], {"global": True, "owner": True})
        self.assertTrue(feature_enabled(settings.read(), "naturalcommand", principal))
        self.assertFalse(feature_enabled(settings.read(), "naturalcommand", "other"))
        await change("commands-off")
        self.assertEqual(snapshot()["commands"], {"global": False, "owner": True})

    async def test_panel_personal_preferences_qq(self):
        await self.check_panel_preferences(fixture.QQ)

    async def test_panel_personal_preferences_lark(self):
        await self.check_panel_preferences(self.providers[0])

    async def check_panel_preferences(self, provider):
        owner = Account(provider, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        principal = self.ids.principal_id(owner)
        settings = self.gateway.chat_settings
        document = settings.read()
        document.update(global_features={"naturalcommand": False, "webresearch": False},
                        preferences={"other": "简短"}, webresearch={"other": True})
        settings.save(document)

        async def change(action, *values, subject=principal):
            request = SettingsRequest.parse({"id": "2" * 32, "section": "chat", "action": action,
                                             "created_at": time.time(), "values": list(values)})
            return await self.gateway._desktop_local_setting(self.runtime, request, owner, subject, None)

        def snapshot():
            return self.gateway._desktop_bili_values(principal, None)["chat"]

        set_mode(self.gateway.path.parent, "daily")
        self.assertIsInstance(await change("owner-commands-off"), LockedSetting)
        set_mode(self.gateway.path.parent, "developer")
        for action in ("owner-commands-off", "owner-web-off"):
            with self.assertRaises(ValueError):
                await change(action)
        self.assertEqual(snapshot()["personal"], "标准")
        for length in ("详细", "简短", "标准"):
            await change("personal", length)
            self.assertEqual(snapshot()["personal"], length)
        with self.assertRaises(PermissionError):
            await change("personal", "详细", subject="other")
        self.assertEqual(settings.read()["preferences"]["other"], "简短")
        await change("commands-on")
        await change("web-on")
        for flag in ("off", "on"):
            await change("owner-commands-" + flag)
            await change("owner-web-" + flag)
            await change("owner-sources-" + flag)
            snap = snapshot()
            self.assertEqual(snap["ownerSources"], flag == "on")
            self.assertEqual(snap["ownerWeb"], flag == "on")
            self.assertEqual(snap["commands"], {"global": True, "owner": flag == "on"})
            self.assertTrue(snap["features"]["webresearch"])
            self.assertTrue(settings.read()["webresearch"]["other"])

    def test_explicit_preferences(self):
        path = self.gateway.chat_settings.path
        set_mode(path.parent, "daily")
        settings = ChatSettings(path)
        self.assertTrue(feature_enabled(settings.read(), "naturalcommand", "a"))
        settings.save({"global_features": {"naturalcommand": False}})
        self.assertTrue(feature_enabled(settings.read(), "naturalcommand", "a"))
        settings.save({"global_features": {"naturalcommand": True}, "naturalcommand": {"a": False}})
        self.assertTrue(feature_enabled(settings.read(), "naturalcommand", "a"))
        set_mode(path.parent, "developer")
        self.assertFalse(feature_enabled(settings.read(), "naturalcommand", "a"))
        self.assertEqual(render("【系统】用户原文", "daily"), "【系统】用户原文")
        self.assertEqual(render(system_text("请确认"), "daily"), "【系统】请确认")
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
