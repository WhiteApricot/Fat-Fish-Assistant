"""Independent checks of scoped public controls against real identity and preference stores."""

import asyncio
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import test_communication as fixture
from fat_fish.communication.model import Account, ChatKind, Conversation, key
from fat_fish.core.identity import Role
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.gateway.desktop_scope import member_apply, member_role, member_snapshot
from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.persona.persona_settings import effective_notes


def request(section, action, *values):
    return SettingsRequest.parse({"section": section, "action": action, "values": list(values),
                                  "id": uuid4().hex, "created_at": time.time()})


class MemberPanelTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory

    def populate(self, address):
        self.owner, self.admin, self.member, self.other = [Account(address, str(i)) for i in range(31, 35)]
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        for account in (self.admin, self.member, self.other):
            self.ids.observe(account)
            self.ids.provision(self.owner, account, Role.ADMIN if account == self.admin else Role.MEMBER)
        self.provider = self.runtime.connections[address].provider
        self.platform = key(address.platform, address.instance)
        self.room = Conversation(address, self.provider.bot, ChatKind.GROUP, "123", "123")
        self.hidden = Conversation(address, self.provider.bot, ChatKind.GROUP, "789", "789")
        self.ids.set_room(self.owner, self.room, "mention", [self.member])
        self.ids.set_room(self.owner, self.hidden, "smart", [self.member])

    def apply(self, actor, section, action, *args, allowed=lambda: True):
        return member_apply(self.gateway, self.runtime, actor, request(section, action, *args), allowed)

    async def chat(self, actor):
        return (await member_snapshot(self.gateway, self.runtime, actor))["chat"]

    async def test_three_persona_catalogs_and_role_visibility(self):
        self.populate(self.providers[0])
        principal = self.ids.principal_id(self.member)
        cfg = self.gateway.chat_settings.read()
        cfg.update(global_persona_notes="原有要求", private_persona_notes={self.ids.principal_id(self.owner): "主人私密"})
        self.gateway.chat_settings.save(cfg)
        self.assertEqual(member_role(self.runtime, self.admin), "admin")
        await self.apply(self.admin, "chat", "web-on")
        await self.apply(self.admin, "chat", "persona-add", "统一语气")
        await self.apply(self.admin, "chat", "persona-edit", "1", "保持礼貌")
        await self.apply(self.member, "chat", "owner-web-off")
        await self.apply(self.member, "chat", "personal", "简短")
        await self.apply(self.member, "chat", "private-persona-add", "要求一")
        await self.apply(self.member, "chat", "private-persona-add", "要求二\n要求三")
        await self.apply(self.member, "chat", "private-persona-remove", "1")
        stale = await self.apply(self.member, "chat", "private-persona-edit", "1", "失效")
        self.assertIsInstance(stale, LockedSetting)
        await self.apply(self.admin, "group", "persona-add", self.platform, "123", "群内要求")
        await self.apply(self.admin, "group", "persona-edit", self.platform, "123", "1", "本群欢迎提问")
        state = await self.chat(self.member)
        self.assertEqual(state["privatePersonaRows"], [{"id": "2", "text": "要求二\n要求三"}])
        self.assertTrue(state["features"]["webresearch"])
        self.assertFalse(state["ownerWeb"])
        self.assertEqual(state["personal"], "简短")
        self.assertEqual(state["platforms"], [])
        for forbidden in ("主人私密", "本群欢迎提问", "保持礼貌", "personaRows", "work", "global", "123", "789"):
            self.assertNotIn(forbidden, json.dumps(state, ensure_ascii=False))
        admin = await self.chat(self.admin)
        self.assertTrue(admin["ownerWeb"])
        self.assertEqual(admin["personaRows"], [{"id": "1", "text": "保持礼貌"}, {"id": "2", "text": "统一语气"}])
        self.assertEqual(admin["privatePersonaRows"], [])
        cfg = self.gateway.chat_settings.read()
        self.assertIn("• 保持礼貌\n• 统一语气", effective_notes(cfg, principal))
        self.assertIn("要求二\n要求三", effective_notes(cfg, principal))
        self.assertIn("本群欢迎提问", effective_notes(cfg, principal, self.room.storage_key))
        self.assertNotIn("要求二", effective_notes(cfg, principal, self.room.storage_key))

    async def test_member_rejections_and_role_revocation(self):
        self.populate(self.providers[0])
        for change in [
            ("chat", "web-off"), ("chat", "commands-off"), ("chat", "persona-add", "不可用"),
            ("chat", "persona-reset"), ("chat", "work-start"), ("memory", "search", "秘密"),
            ("group", "persona-add", self.platform, "123", "拒绝"), ("group", "mode", self.platform, "123", "smart"),
            ("platform-access", "add", self.platform, "groups", "333"), ("interaction", "full"),
        ]:
            with self.subTest(change=change), self.assertRaises(PermissionError):
                await self.apply(self.member, *change)
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "chat", "personal", "详细", allowed=lambda: False)
        with self.assertRaises(PermissionError):
            await self.apply(self.admin, "platform-access", "add", self.platform, "blocked", "33")
        await self.apply(self.admin, "platform-access", "add", self.platform, "groups", "333")
        self.assertIn("333", self.ids.rooms_for_admin(self.admin, bot=self.provider.bot))
        await self.apply(self.admin, "platform-access", "remove", self.platform, "groups", "333")
        self.ids.provision(self.owner, self.admin, Role.MEMBER)
        with self.assertRaises(PermissionError):
            await self.apply(self.admin, "chat", "web-on")
        self.ids.provision(self.owner, self.member, Role.BLOCKED)
        with self.assertRaises(PermissionError):
            await self.chat(self.member)
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "chat", "personal", "简短")

    async def test_lark_moderation_is_local_and_confirmation_is_single_use(self):
        self.populate(self.providers[0])
        dm = Conversation(self.member.provider, self.provider.bot, ChatKind.PRIVATE, self.member.subject, self.member.subject)
        self.ids.set_native_access(self.member, dm, allowed=True)
        group = self.platform, "123"
        change = request("group", "moderator-review", *group, self.member.subject)
        await member_apply(self.gateway, self.runtime, self.admin, change, lambda: True)
        with self.assertRaises(PermissionError):
            await self.apply(self.owner, "group", "moderator-confirm", *group, change.request_id)
        with self.assertRaises(PermissionError):
            await self.apply(self.admin, "group", "moderator-confirm", self.platform, "789", change.request_id)
        await self.apply(self.admin, "group", "moderator-confirm", *group, change.request_id)
        with self.assertRaises(PermissionError):
            await self.apply(self.admin, "group", "moderator-confirm", *group, change.request_id)
        await self.apply(self.member, "group", "block-add", *group, self.other.subject)
        await self.apply(self.member, "group", "persona-add", *group, "幽默")
        self.assertTrue(self.ids.is_room_blocked(self.room, self.other))
        self.assertFalse(self.ids.is_room_blocked(self.hidden, self.other))
        platform, = (await self.chat(self.member))["platforms"]
        entry, = platform["groups"]
        self.assertFalse(platform["canWhitelist"] or entry["canAssign"])
        self.assertNotIn("blocked", platform)
        self.assertEqual(entry["blocked"], [self.other.subject])
        self.assertEqual(entry["personaRows"], [{"id": "1", "text": "幽默"}])
        self.assertIn(self.member.subject, entry["moderators"])
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "group", "moderator-review", *group, self.other.subject)
        await self.apply(self.member, "group", "block-remove", *group, self.other.subject)
        await self.apply(self.member, "group", "persona-remove", *group, "1")
        self.gateway.memory_bridge.options = lambda: {"enabled": True}
        for value, expected in (("off", "暂停"), ("status", "暂停"), ("on", "开启")):
            self.assertIn(expected, await self.apply(self.member, "group", "memory", *group, value))
        await self.apply(self.admin, "group", "moderator-remove", *group, self.member.subject)
        self.assertEqual((await self.chat(self.member))["platforms"], [])
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "group", "memory", *group, "off")

    async def test_qq_trust_is_not_panel_access_and_cache_never_substitutes_for_live_check(self):
        self.populate(fixture.QQ)
        self.ids.require_native_access(fixture.QQ)
        dm = Conversation(fixture.QQ, self.provider.bot, ChatKind.PRIVATE, self.member.subject, self.member.subject)
        self.ids.set_native_access(self.member, dm, allowed=True)
        _, revision, epoch = self.ids.trusted_room_status(self.owner, self.hidden)
        self.ids.change_room_trust(self.owner, self.hidden, trusted=True, expected=(revision, epoch))

        async def native(account, room, identities, *, delegated):
            self.assertTrue(delegated)
            identities.set_native_access(account, room, allowed=room == self.room)

        self.provider.refresh_delivery_access = AsyncMock(side_effect=native)
        platform, = (await self.chat(self.member))["platforms"]
        entry, = platform["groups"]
        self.assertEqual(entry["id"], "123")
        self.assertNotIn("trusted", entry)
        for action, subject, value in (("mode", "789", "smart"), ("trust-review", "123", "on"),
                                       ("moderator-review", "123", "34")):
            with self.assertRaises(PermissionError):
                await self.apply(self.member, "group", action, self.platform, subject, value)
        await self.apply(self.member, "group", "mode", self.platform, "123", "smart")
        self.provider.refresh_delivery_access.side_effect = TimeoutError
        self.assertEqual((await self.chat(self.member))["platforms"], [])
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "group", "mode", self.platform, "123", "mention")

    async def test_native_lark_approval_is_one_panel_request_only(self):
        self.populate(self.providers[0])

        async def check(account, room):
            return account == self.member and room == self.room

        self.provider.panel_moderator = AsyncMock(side_effect=check)
        platform, = (await self.chat(self.member))["platforms"]
        entry, = platform["groups"]
        self.assertEqual(entry["id"], self.room.peer)
        self.assertFalse(entry["canAssign"])
        self.assertFalse(self.runtime.permissions.conversation(self.member, self.room).room_moderator)
        await self.apply(self.member, "group", "cooldown", self.platform, "123", "60")
        await self.apply(self.member, "group", "block-add", self.platform, "123", self.other.subject)
        self.assertTrue(self.ids.is_room_blocked(self.room, self.other))
        self.provider.panel_moderator.side_effect = TimeoutError
        self.assertEqual((await self.chat(self.member))["platforms"], [])
        with self.assertRaises(PermissionError):
            await self.apply(self.member, "group", "cooldown", self.platform, "123", "70")
        self.assertFalse(self.runtime.permissions.conversation(self.member, self.room).room_moderator)

    async def test_memory_content_scopes_corrections_and_confirmation(self):
        self.populate(self.providers[0])
        self.gateway.memory_bridge.options = lambda: {"enabled": True}
        group = self.platform, "123"

        async def change(action, *values, actor=self.admin):
            return await self.apply(actor, "group", "memory-" + action, *group, *values)

        async def wait_for(text):
            for _ in range(80):
                result = await change("search", text)
                if text in result:
                    self.assertRegex(result, r"^[a-f0-9]{24} · 群聊记录 · ")
                    return result[:24]
                await asyncio.sleep(.025)
            self.fail(result)

        await self.apply(self.admin, "group", "memory", *group, "on")
        self.assertIsInstance(await change("search", "咖啡"), LockedSetting)
        with patch("fat_fish.gateway.desktop_group_memory._present", new=AsyncMock(return_value=True)):
            self.assertIn("已提交", await change("remember", "我喜欢冰咖啡"))
            handle = await wait_for("冰咖啡")
            self.assertNotIn("冰咖啡", json.dumps(await self.chat(self.admin), ensure_ascii=False))
            self.assertIsInstance(await change("update", handle, "我喜欢绿茶", actor=self.owner), LockedSetting)
            owner_result = await change("search", "冰咖啡", actor=self.owner)
            self.assertIn("冰咖啡", owner_result)
            self.assertIsInstance(await change("update", owner_result[:24], "我喜欢绿茶", actor=self.owner), LockedSetting)
            self.assertIn("已提交", await change("update", handle, "我喜欢柠檬茶"))
            handle = await wait_for("柠檬茶")
            req = request("group", "memory-delete-review", *group, handle)
            await member_apply(self.gateway, self.runtime, self.admin, req, lambda: True)
            with self.assertRaises(PermissionError):
                await change("delete-confirm", req.request_id, actor=self.owner)
            with self.assertRaises(PermissionError):
                await change("reset-confirm", req.request_id)
            self.assertIn("已取消", await change("delete-cancel", req.request_id))
            with self.assertRaises(PermissionError):
                await change("delete-confirm", req.request_id)
            await member_apply(self.gateway, self.runtime, self.admin, req, lambda: True)
            self.assertIn("删除", await change("delete-confirm", req.request_id))
            self.assertNotIn("柠檬茶", await change("search", "柠檬茶"))
            self.assertIn("已提交", await change("remember", "我喜欢绿茶"))
            await wait_for("绿茶")
            req = request("group", "memory-reset-review", *group, "reset")
            await member_apply(self.gateway, self.runtime, self.admin, req, lambda: True)
            self.assertIn("已清空", await change("reset-confirm", req.request_id))
            self.assertNotIn("绿茶", await change("search", "绿茶"))

    def test_only_persona_body_accepts_multiple_lines(self):
        for change in (("chat", "persona-edit", "1 2", "text"), ("chat", "private-persona-add", "x"*(4*1024*1024+1)),
                       ("group", "persona-add", "q\nq", "1", "text"),
                       ("group", "persona-edit", "q", "1", "1\n2", "text"),
                       ("group", "memory", "q", "1", "reset")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                request(*change)


class PanelNativeChecks(unittest.IsolatedAsyncioTestCase):
    async def test_feishu_explicit_open_id_and_manager_list(self):
        from fat_fish.adapters.lark_communication import LarkCommunication

        address = fixture.ProviderId("lark", "office")
        room = Conversation(address, "ou_bot", ChatKind.GROUP, "oc_book", "oc_book")
        actor = Account(address, "ou_actor")
        details = SimpleNamespace(owner_id="ou_owner", user_manager_id_list=["ou_actor"])
        reply = SimpleNamespace(success=lambda: True, data=details)
        adapter, sdk = MagicMock(), MagicMock()
        adapter.bot_open_id = room.bot
        adapter.lark_api.im.v1.chat.aget = AsyncMock(return_value=reply)
        provider = SimpleNamespace(address=address, bot=room.bot, healthy=AsyncMock(return_value=True),
                                   context=SimpleNamespace(platform_instance=lambda: adapter),
                                   outbound_origin=lambda target: LarkCommunication.outbound_origin(provider, target))
        with patch.dict("sys.modules", {"lark_oapi.api.im.v1": sdk}):
            self.assertTrue(await LarkCommunication.panel_moderator(provider, actor, room))
            builder = sdk.GetChatRequest.builder.return_value
            builder.chat_id.assert_called_once_with("oc_book")
            builder.chat_id.return_value.user_id_type.assert_called_once_with("open_id")
            details.user_manager_id_list = "ou_actor"
            self.assertFalse(await LarkCommunication.panel_moderator(provider, actor, room))
            details.owner_id = actor.subject
            self.assertTrue(await LarkCommunication.panel_moderator(provider, actor, room))
            reply.success = lambda: False
            self.assertFalse(await LarkCommunication.panel_moderator(provider, actor, room))

    def test_group_memory_receipt_marked_private(self):
        from tempfile import TemporaryDirectory
        from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox

        with TemporaryDirectory() as root:
            box = BiliSettingsMailbox(root)
            req = request("group", "memory-search", "qq", "123", "关键词")
            box.finish(req, True, "仅本页可见")
            receipt = json.loads((box.root / "result.json").read_text("utf8"))
            self.assertEqual(receipt["section"], "memory")
            self.assertEqual(receipt["id"], req.request_id)
