import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

import test_communication as fixture
from fat_fish.commands.usage_mode import set_mode
from fat_fish.communication.model import Account, Conversation, ChatKind, key
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.work.security import Requester
from fat_fish.work.store import WorkStore


class PanelScopeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory

    def bind(self, provider):
        self.actor = Account(provider, "31")
        self.ids.confirm_owner_challenge(self.actor, self.ids.issue_owner_challenge(self.actor))
        self.principal = self.ids.principal_id(self.actor)
        self.bot = self.runtime.connections[provider].provider.bot
        self.platform = key(provider.platform, provider.instance)

    async def change(self, section, action, *values):
        request = SettingsRequest.parse(dict(section=section, action=action, values=list(values),
                                              id=uuid4().hex, created_at=time.time()))
        return await self.gateway._desktop_local_setting(self.runtime, request, self.actor, self.principal, None)

    def read(self):
        values = self.gateway._desktop_bili_values(self.principal, None)
        self.gateway._desktop_list_labels(self.runtime, values)
        return values["chat"]

    async def test_qq(self):
        await self.group_case(fixture.QQ)

    async def test_lark(self):
        await self.group_case(self.providers[0])

    async def group_case(self, provider):
        self.bind(provider)
        set_mode(self.gateway.path.parent, "developer")
        await self.change("platform-access", "add", self.platform, "groups", "123")
        await self.change("chat", "web-on")
        for action, value in (("mode", "smart"), ("web", "off"), ("sources", "off"),
                              ("commands", "off"), ("cooldown", "350")):
            await self.change("group", action, self.platform, "123", value)
        snapshot = self.read()
        platform = next(item for item in snapshot["platforms"] if item["key"] == self.platform)
        self.assertTrue(platform["ownerBound"])
        self.assertEqual(platform["ownerAccounts"], 1)
        group, = platform["groups"]
        self.assertTrue(group["editable"])
        self.assertEqual(group["mode"], "smart")
        self.assertEqual(group["cooldown"], 350)
        self.assertFalse(group["web"] or group["sources"] or group["commands"])
        self.assertTrue(snapshot["commands"]["owner"] and snapshot["ownerWeb"] and snapshot["ownerSources"])
        set_mode(self.gateway.path.parent, "daily")
        self.assertIsInstance(await self.change("group", "commands", self.platform, "123", "on"), LockedSetting)
        for action, value in (("mode", "open"), ("web", "global"), ("cooldown", "29"), ("cooldown", "1801")):
            with self.assertRaises(ValueError):
                await self.change("group", action, self.platform, "123", value)
        foreign = next(item for item in snapshot["platforms"] if item["key"] != self.platform)
        self.assertFalse(foreign["ownerBound"])
        await self.change("platform-access", "add", foreign["key"], "groups", "123")
        with self.assertRaises(PermissionError):
            await self.change("group", "mode", foreign["key"], "123", "smart")
        await self.change("platform-access", "remove", self.platform, "groups", "123")
        with self.assertRaises(PermissionError):
            await self.change("group", "mode", self.platform, "123", "mention")

    async def test_trust_confirm_is_bound_to_admission_and_owner(self):
        self.bind(fixture.QQ)
        group = (self.platform, "123")
        await self.change("platform-access", "add", self.platform, "groups", "123")
        def trusted():
            return next(item for item in self.read()["platforms"] if item["key"] == self.platform)["groups"][0]["trusted"]
        async def review(value):
            await self.change("group", "trust-review", *group, value)
            return self.gateway._desktop_trust[0]
        self.assertFalse(trusted())
        token = await review("on")
        await self.change("group", "trust-cancel", *group, token)
        with self.assertRaises(PermissionError):
            await self.change("group", "trust-confirm", *group, token)
        token = await review("on")
        await self.change("platform-access", "remove", self.platform, "groups", "123")
        await self.change("platform-access", "add", self.platform, "groups", "123")
        with self.assertRaises(PermissionError):
            await self.change("group", "trust-confirm", *group, token)
        self.assertFalse(trusted())
        token = await review("on")
        self.gateway._desktop_trust = (*self.gateway._desktop_trust[:-1], 0)
        with self.assertRaises(PermissionError):
            await self.change("group", "trust-confirm", *group, token)
        token = await review("on")
        await self.change("group", "trust-confirm", *group, token)
        self.assertTrue(trusted())
        with self.assertRaises(PermissionError):
            await self.change("group", "trust-confirm", *group, token)
        await self.change("group", "trust-confirm", *group, await review("off"))
        self.assertFalse(trusted())

    async def test_lark_cannot_grant_qq_trust(self):
        self.bind(self.providers[0])
        await self.change("platform-access", "add", self.platform, "groups", "123")
        with self.assertRaises(PermissionError):
            await self.change("group", "trust-review", self.platform, "123", "on")

    async def test_task_projection_is_scoped_and_cancel_uses_service(self):
        self.bind(fixture.QQ)
        room = Conversation(fixture.QQ, self.bot, ChatKind.PRIVATE, self.actor.subject, self.actor.subject)
        requester = Requester.from_conversation(self.runtime.permissions.conversation(self.actor, room), self.actor, room)
        store = WorkStore(self.gateway.path.parent/"tasks.sqlite3")
        transport = SimpleNamespace(link=SimpleNamespace(worker_id="w"), worker_id="w")
        service = SimpleNamespace(store=store, transport=transport, control=AsyncMock(), cancel_requests={})
        self.gateway._work_service = service
        def create(owner, state):
            row, _ = store.create(uuid4().hex, owner, "w", "agent.run", {"text": "private"}, {})
            store.event(row["id"], "w", 1, state, {"result": "secret"})
            return row["id"]
        current = create(requester, "running")
        done = create(requester, "succeeded")
        other = create(Requester("other", requester.account, requester.conversation, "owner"), "running")
        tasks = self.read()["work"]["tasks"]
        self.assertEqual({row["id"] for row in tasks}, {current, done})
        self.assertNotIn("secret", str(tasks))
        self.assertNotIn("private", str(tasks))
        await self.change("task", "cancel", current)
        for task in (done, other, "invalid"):
            with self.assertRaises((ValueError, PermissionError)):
                await self.change("task", "cancel", task)
        transport.link = None
        with self.assertRaises(ValueError):
            await self.change("task", "cancel", current)
        service.control.assert_awaited_once_with(requester, current, "task.cancel")
