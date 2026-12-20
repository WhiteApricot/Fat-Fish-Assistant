"""The public login service uses only a principal resolved by the admitted private chat."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.core.identity import Role
from fat_fish.gateway import panel_access as access
from fat_fish.persona.chat_settings import SettingsDocument


class PanelAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 0
        self.role = Role.MEMBER
        self.principal = "me"
        identities = Obj(resolve_principal=lambda actor: (self.principal, self.role))
        self.settings = SettingsDocument()
        self.settings.daily = True
        self.gateway = Obj(path=Path(self.temp.name) / "platforms.json", context=None,
                           runtime=Obj(identities=identities), chat_settings=Obj(read=lambda: self.settings),
                           _send_command_receipt=AsyncMock())
        self.service = self.gateway._panel_access = access.PanelAccess(self.gateway, lambda: self.now)
        self.addAsyncCleanup(self.service.close)

    async def redeem(self, code):
        return await self.service.dispatch(dict(op="redeem", code=code, role="owner"))

    async def test_rotation_replay_and_unbinding(self):
        first, second = [self.service.issue("actor", "me") for _ in range(2)]
        with self.assertRaises(PermissionError):
            await self.redeem(first)
        results = await asyncio.gather(self.redeem(second), self.redeem(second), return_exceptions=True)
        self.assertIsInstance(results[1], PermissionError)
        self.assertEqual(results[0]["role"], "member")
        query = dict(op="check", session=results[0]["session"])
        self.principal = "somebody"
        with self.assertRaises(PermissionError):
            await self.service.dispatch(query)
        self.principal = "me"
        with self.assertRaises(PermissionError):
            await self.service.dispatch(query)

    async def test_expired_and_role_change(self):
        code = self.service.issue("actor", "me")
        self.now = 180
        with self.assertRaises(PermissionError):
            await self.redeem(code)
        for role, elapsed in [(Role.ADMIN, 0), (Role.OWNER, 3600), (Role.BLOCKED, 0)]:
            self.role = Role.OWNER
            token = await self.redeem(self.service.issue("actor", "me"))
            self.assertEqual(token["role"], "owner")
            query = dict(op="check", session=token["session"])
            self.role = role
            self.now += elapsed
            with self.assertRaises(PermissionError):
                await self.service.dispatch(query)

    async def test_scoped_review_cannot_be_spent_for_another_group(self):
        token = (await self.redeem(self.service.issue("actor", "me")))["session"]
        async def action(verb, target="target"):
            return await self.service.dispatch(dict(op="apply", session=token, id="1"*32,
                body=dict(section="group", action="moderator-"+verb, values=["platform", "group", target])))
        with patch.object(access, "member_apply", AsyncMock(return_value="ok")) as apply:
            await action("review")
            with self.assertRaises(PermissionError):
                await action("confirm", "other")
            await action("review")
            await action("confirm")
            self.assertEqual(apply.await_args.args[3].command[-1], "1"*32)
            with self.assertRaises(PermissionError):
                await action("confirm")

    async def test_local_bridge_auth_and_cleanup(self):
        await self.service.start()
        meta = json.loads(self.service.file.read_text())
        code = self.service.issue("actor", "me")
        for key in ("bad", meta["key"]):
            reader, writer = await asyncio.open_connection("127.0.0.1", meta["port"])
            writer.write(json.dumps(dict(op="redeem", key=key, code=code)).encode()+b"\n")
            await writer.drain()
            raw = await reader.read()
            writer.close()
            await writer.wait_closed()
            self.assertNotIn(code.encode(), raw)
            if key == "bad":
                self.assertFalse(raw)
            else:
                self.assertEqual(json.loads(raw)["role"], "member")
        await self.service.close()
        self.assertFalse(self.service.file.exists())

    async def test_private_only_and_separate_explanation(self):
        event = Obj(unified_msg_origin="test", stop_event=lambda: None, set_extra=lambda *_: None,
                    plain_result=str, send=AsyncMock(), get_extra=lambda *_: None)
        msg = Obj(text="/panel", sender="actor", media=(), reply_to=None,
                  conversation=Obj(provider=Obj(platform="qq")))
        async def handle(private=True):
            return await access.handle_panel(self.gateway, event, msg, Obj(principal_id="me"), private, lambda: True)
        self.assertTrue(await handle(False))
        event.send.assert_not_called()
        self.assertTrue(await handle())
        code = event.send.await_args.args[0]
        self.assertRegex(code, r"^[A-Za-z0-9_-]{24}$")
        self.assertNotIn(code, self.gateway._send_command_receipt.await_args.args[-1])
        await self.redeem(code)
        msg.text = "我想登录面板，请发给我口令"
        with patch.object(access, "classify_scoped_intent", AsyncMock(return_value="panel")), \
             patch.object(access, "render", AsyncMock(return_value="三分钟内使用，记得保密。")) as render:
            self.assertTrue(await handle())
            secret = event.send.await_args_list[-2].args[0]
            self.assertNotIn(secret, str(render.await_args))
            self.assertEqual(event.send.await_args.args, ("三分钟内使用，记得保密。",))
            await self.redeem(secret)


class GatewayCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_message_is_two_deliveries_and_not_a_memory(self):
        from test_communication import VerifiedIdentityTests, Account, QQ
        self.start_memory = VerifiedIdentityTests.start_memory.__get__(self)
        await VerifiedIdentityTests.asyncSetUp(self)
        self.gateway._panel_access = access.PanelAccess(self.gateway)
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        for address in self.providers[:2]:
            account = Account(address, "32")
            self.ids.observe(account)
            self.ids.provision(owner, account, Role.MEMBER)
            with patch.object(self.gateway.memory_bridge, "sent", AsyncMock()) as sent:
                event = await VerifiedIdentityTests.event(self, account, "/panel")
                self.assertEqual(len(event.sent), 2)
                code, explanation = event.sent
                self.assertRegex(code, r"^[A-Za-z0-9_-]{24}$")
                self.assertTrue(explanation.startswith("【系统】"))
                self.assertNotIn(code, explanation)
                self.assertNotIn(code, str(sent.await_args_list))
                result = await self.gateway._panel_access.dispatch(dict(op="redeem", code=code))
                self.assertEqual(result["role"], "member")
                for file in self.gateway.path.parent.rglob("*"):
                    if file.is_file():
                        self.assertNotIn(code.encode(), file.read_bytes())
