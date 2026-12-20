"""Panel admission, binding replacement and persona parity at authenticated boundaries."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import test_communication as fixture
from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId, key
from fat_fish.core.identity import IdentityDirectory, Role
from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox, SettingsRequest
from fat_fish.gateway.panel_access import PanelAccess
from fat_fish.persona.persona_settings import effective_notes


class PanelIdentityTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory
    event = fixture.VerifiedIdentityTests.event

    def native(self):
        self.owner = Account(fixture.QQ, "31")
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        self.actor = Account(fixture.QQ, "32")
        self.provider = self.runtime.connections[fixture.QQ].provider
        self.provider.requires_native_access = True
        self.ids.require_native_access(fixture.QQ)
        self.friend = True
        self.moderator = True
        self.now = 0
        self.service = self.gateway._panel_access = PanelAccess(self.gateway, lambda: self.now)
        self.addAsyncCleanup(self.service.close)
        self.dm = Conversation(fixture.QQ, self.provider.bot, ChatKind.PRIVATE, "32", "32")
        self.group = Conversation(fixture.QQ, self.provider.bot, ChatKind.GROUP, "123", "123")
        self.ids.set_room(self.owner, self.group, "mention")

        async def verified(event, message, ids):
            ids.set_native_access(message.sender, message.conversation, allowed=self.friend)
            return self.friend

        async def refresh(actor, room, ids, *, delegated=False):
            ids.set_native_access(actor, room, allowed=self.moderator if delegated else self.friend)

        self.provider.refresh_native_access = AsyncMock(side_effect=verified)
        self.provider.refresh_delivery_access = AsyncMock(side_effect=refresh)

    async def panel(self):
        event = await self.event(self.actor, "/panel")
        self.assertEqual(len(event.sent), 2)
        self.assertRegex(event.sent[0], r"^[A-Za-z0-9_-]{24}$")
        return event.sent

    async def test_first_private_qq_friend_uses_existing_effective_role_without_promotion(self):
        self.native()
        self.assertIsNone(self.ids.principal_id(self.actor))
        code, _ = await self.panel()
        original = self.ids.resolve_principal(self.actor)
        self.assertEqual(str(UUID(original[0])), original[0])
        self.assertEqual(original[1], Role.VISITOR)
        session = await self.service.dispatch(dict(op="redeem", code=code))
        self.assertEqual(session["role"], "member")
        self.assertEqual(session["subject"], original[0])

        async def call(op, **args):
            return await self.service.dispatch(dict(op=op, session=session["session"], **args))

        self.assertEqual((await call("check"))["subject"], original[0])
        view = await call("snapshot")
        self.assertNotIn("subject", view)
        self.assertNotIn(original[0], json.dumps(view))
        platform, = view["chat"]["platforms"]
        self.assertEqual([g["id"] for g in platform["groups"]], ["123"])

        async def change(section, action, *values):
            return await call("apply", id=uuid4().hex, body=dict(section=section, action=action, values=list(values)))

        self.assertTrue((await change("chat", "private-persona-add", "只在个人范围"))["accepted"])
        self.assertTrue((await change("group", "cooldown", platform["key"], "123", "350"))["accepted"])
        with self.assertRaises(PermissionError):
            await change("chat", "persona-add", "禁止提升")
        self.assertEqual(self.ids.resolve_principal(self.actor), original)
        self.assertEqual(self.gateway.chat_settings.read()["private_persona_notes"], {original[0]: "只在个人范围"})
        self.moderator = False
        self.assertEqual((await call("snapshot"))["chat"]["platforms"], [])
        with self.assertRaises(PermissionError):
            await change("group", "cooldown", platform["key"], "123", "360")
        self.friend = False
        with self.assertRaises(PermissionError):
            await call("snapshot")
        self.friend = True
        with self.assertRaises(PermissionError):
            await call("check")
        self.assertEqual(self.ids.resolve_principal(self.actor), original)

    async def test_policy_and_native_revocation(self):
        self.native()
        def policy(**fields):
            self.service.policy_file.write_text(json.dumps(fields), encoding="utf8")

        policy(ttl=91, hours=3, members=True, moderators=False)
        code, note = await self.panel()
        self.assertIn("91 秒", note)
        self.now = 91
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="redeem", code=code))
        code, _ = await self.panel()
        result = await self.service.dispatch(dict(op="redeem", code=code))
        token = result["session"]
        self.assertEqual(self.service.sessions[token].until, self.now + 10800)
        data = await self.service.dispatch(dict(op="snapshot", session=token))
        self.assertEqual(data["chat"]["platforms"], [])
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="apply", session=token, id=uuid4().hex,
                body=dict(section="group", action="mode", values=[key("qq", fixture.QQ.instance), "123", "smart"])))
        policy(members=False)
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="check", session=token))
        with self.assertRaises(PermissionError):
            self.service.issue(self.actor, result["subject"])
        policy(ttl=20)
        with self.assertRaises(PermissionError):
            self.service.issue(self.actor, result["subject"])
        policy()
        code, _ = await self.panel()
        self.provider.refresh_delivery_access.side_effect = TimeoutError
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="redeem", code=code))

    async def test_relink_does_not_revive_a_previous_session(self):
        self.native()
        actor = Account(self.providers[0], "ou_guest")
        self.ids.confirm_platform_link(actor, self.ids.issue_platform_link(self.owner))
        principal = self.ids.principal_id(self.owner)
        code = self.service.issue(actor, principal)
        grant = await self.service.dispatch(dict(op="redeem", code=code))
        self.ids.unlink(self.owner, actor)
        self.ids.confirm_platform_link(actor, self.ids.issue_platform_link(self.owner))
        self.assertEqual(self.ids.principal_id(actor), principal)
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="check", session=grant["session"]))

    async def test_bili_session_checks_dm_outside_poll_delivery(self):
        self.native()
        address = ProviderId("bilibili", "test")
        provider = fixture.VerifiedProvider(address)
        self.runtime.register(provider)
        await self.runtime.enable(address)
        actor = Account(address, "123")
        room = Conversation(address, provider.bot, ChatKind.PRIVATE, actor.subject, "dm")
        self.ids.confirm(actor, self.ids.invite(self.owner, self.owner, actor))
        principal = self.ids.principal_id(self.owner)
        live = True
        self.runtime.identity_binding_routes["bilibili"] = Obj(
            memory_authorized=lambda rt, account, dm, who: live and dm == room and account == actor and who == principal)
        self.ids.set_native_access(actor, room, allowed=True)
        code = self.service.issue(actor, principal)
        self.ids.set_native_access(actor, room, allowed=False)
        grant = await self.service.dispatch(dict(op="redeem", code=code))
        self.assertEqual(grant["subject"], principal)
        live = False
        with self.assertRaises(PermissionError):
            await self.service.dispatch(dict(op="check", session=grant["session"]))

    async def test_persona_slash_panel_ipc_and_legacy_multiline(self):
        self.native()
        code, _ = await self.panel()
        result = await self.service.dispatch(dict(op="redeem", code=code))
        long_text = "长句" * 1500
        await self.event(self.actor, "/privatepersona add " + long_text)
        await self.event(self.actor, "/persona add 第二条")
        principal = result["subject"]
        notes = effective_notes(self.gateway.chat_settings.read(), principal)
        self.assertIn(long_text + "\n• 第二条", notes)
        self.assertEqual(effective_notes({"global_persona_notes": "旧版\n原样保留"}, principal), "旧版\n原样保留")
        await self.service.start()
        port = self.service.server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = dict(section="chat", action="private-persona-edit", values=["1", "长" * 9000])
        writer.write(json.dumps(dict(op="apply", session=result["session"], key=self.service.key,
                                     id=uuid4().hex, body=body)).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await reader.read())
        writer.close()
        await writer.wait_closed()
        self.assertTrue(reply["accepted"])
        await self.event(self.actor, "/persona remove 2")
        self.assertEqual(effective_notes(self.gateway.chat_settings.read(), principal), "长" * 9000)
        box = BiliSettingsMailbox(self.gateway.path.parent)
        payload = dict(body, id=uuid4().hex, created_at=time.time())
        box.request.write_text(json.dumps(payload), encoding="utf8")
        self.assertEqual(box._read(box.request), payload)
        for section, action, scope in (("chat", "persona-add", []), ("group", "persona-add", ["platform", "123"])):
            req = SettingsRequest.parse(dict(payload, section=section, action=action, values=[*scope, long_text]))
            self.assertEqual(req.command[-1], long_text)


class BindingReplacementTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "identity.db"
        self.ids = IdentityDirectory(self.path)
        self.qq = ProviderId("qq", "test")
        self.bili = ProviderId("bilibili", "test")
        self.owner = Account(self.qq, "31")
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        self.source = Account(self.qq, "32")
        self.target = Account(self.bili, "123")
        self.principal = self.ids.observe(self.source)
        self.previous = self.ids.observe(self.target)
        self.ids.provision(self.owner, self.target, Role.MEMBER)
        self.ids.require_native_access(self.qq)
        self.dm = Conversation(self.qq, "900", ChatKind.PRIVATE, "32", "32")
        self.ids.set_native_access(self.source, self.dm, allowed=True)

    def issue(self):
        token = self.ids.invite(self.source, self.source, self.target, context="fixture", native_bot="900")
        return self.ids._digest(token)

    def confirm(self, digest, authorize=True):
        return self.ids.confirm_scoped_invitation(self.target, digest, "fixture", self.ids.clock(),
                                                  authorize=lambda: authorize, acknowledge=True)

    def test_scoped_target_previously_observed_must_confirm_before_cleanup(self):
        digest = self.issue()
        self.assertEqual(self.ids.scoped_invitation_peers("fixture"), ("123",))
        with self.assertRaises(PermissionError):
            self.confirm(digest, False)
        with patch.object(self.ids, "_audit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.confirm(digest)
        self.assertEqual(self.ids.pending_principal_cleanup(), ())
        self.assertEqual(self.ids.principal_id(self.target), self.previous)
        self.assertEqual(self.confirm(digest), self.principal)
        self.assertEqual(self.ids.resolve_principal(self.target), (self.principal, Role.VISITOR))
        self.assertTrue(self.ids.binding_receipt_allowed(digest, self.target, "fixture"))
        self.assertEqual(IdentityDirectory(self.path).pending_principal_cleanup(), ((self.previous, 15),))
        self.ids.set_native_access(self.source, self.dm, allowed=False)
        self.assertFalse(self.ids.binding_receipt_allowed(digest, self.target, "fixture"))
        with self.assertRaises(PermissionError):
            self.confirm(digest)

    def test_admin_and_blocked_targets_rechecked_before_either_replacement(self):
        digest = self.issue()
        token = self.ids.issue_platform_link(self.source)
        for role in (Role.ADMIN, Role.BLOCKED):
            self.ids.provision(self.owner, self.target, role)
            with self.assertRaises(PermissionError):
                self.confirm(digest)
            with self.assertRaises(PermissionError):
                self.issue()
            with self.assertRaises(PermissionError):
                self.ids.confirm_platform_link(self.target, token)
            self.assertEqual(self.ids.principal_id(self.target), self.previous)
            self.assertEqual(self.ids.pending_principal_cleanup(), ())

    def test_member_with_multiple_bindings_cannot_be_displaced(self):
        digest = self.issue()
        second = Account(ProviderId("lark", "test"), "ou_1")
        self.ids.confirm_platform_link(second, self.ids.issue_platform_link(self.target))
        with self.assertRaises(PermissionError):
            self.confirm(digest)
        with self.assertRaises(PermissionError):
            self.ids.confirm_platform_link(self.target, self.ids.issue_platform_link(self.source))
        self.assertEqual(self.ids.principal_id(second), self.previous)
        self.assertEqual(self.ids.pending_principal_cleanup(), ())

    def test_regular_replacement_advances_revision_and_protects_the_owner(self):
        token = self.ids.issue_platform_link(self.source)
        revision = self.ids.authorization_revision()
        self.assertEqual(self.ids.confirm_platform_link(self.target, token), self.previous)
        self.assertGreater(self.ids.authorization_revision(), revision)
        self.assertEqual(self.ids.pending_principal_cleanup(), ((self.previous, 15),))
        other = Account(ProviderId("lark", "test"), "ou_member")
        self.ids.observe(other)
        with self.assertRaises(PermissionError):
            self.ids.confirm_platform_link(self.owner, self.ids.issue_platform_link(other))

    def test_native_revocation_prevents_polling_confirmation_and_account_loss(self):
        digest = self.issue()
        token = self.ids.issue_platform_link(self.source, native_bot="900")
        self.ids.set_native_access(self.source, self.dm, allowed=False)
        self.assertEqual(self.ids.scoped_invitation_peers("fixture"), ())
        with self.assertRaises(PermissionError):
            self.confirm(digest)
        with self.assertRaises(PermissionError):
            self.ids.confirm_platform_link(self.target, token)
        self.assertEqual(self.ids.principal_id(self.target), self.previous)
        self.assertEqual(self.ids.pending_principal_cleanup(), ())
