"""Desktop mailbox and chat share a single, scoped XHS policy."""

import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.gateway.desktop_xhs import apply, snapshot
from fat_fish.gateway.management_event import DesktopSettingEvent
from fat_fish.gateway.xhs_commands import XhsRuntime


def request(action, *args):
    return SettingsRequest.parse(dict(id="a" * 32, section="xhs", action=action,
                                      values=list(args), created_at=time.time()))


class DesktopXhs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"FFA_XHS_BOT_ID": "1" * 24}))
        private = Path(self.enterContext(TemporaryDirectory()))
        self.gateway = SimpleNamespace(path=private / "state.db", _stopping=False)
        self.gateway.xhs = XhsRuntime(self.gateway)
        root = self.gateway.xhs.root
        root.mkdir()
        (root / "account.json").write_text(json.dumps({"account": "1" * 24, "cookies": "SECRET"}))
        self.owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        self.runtime = SimpleNamespace(authorize=lambda _: self.owner)
        addr = ProviderId("qq", "q")
        room = Conversation(addr, "bot", ChatKind.PRIVATE, "owner", "owner")
        self.msg = MessageEvent(room, Account(addr, "owner"), "msg", time.time(), "")

    async def command(self, action, *args):
        self.event = DesktopSettingEvent()
        return await apply(self.gateway, self.runtime, self.msg, self.owner, "owner",
                           request(action, *args), self.event)

    def test_reject_untyped_actions(self):
        for args in (("publish", "send"), ("auto", "comment", "on"), ("interaction", "full /send"),
                     ("quota", "3", "20 on"), ("schedule", "24"), ("budget", "21"),
                     ("confirm", "deadbeef00 extra"), ("login",), ("logout",), ("account", "login")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                request(*args)

    async def test_preview_confirm_and_chat(self):
        result = await self.command("interaction", "restricted")
        self.assertFalse(self.event.applied)
        self.assertEqual(self.event.code, "review")
        token = re.search(r"confirm ([0-9a-f]{10})", result)[1]
        await self.command("confirm", token)
        self.assertTrue(self.event.applied)
        await self.command("confirm", token)
        self.assertFalse(self.event.applied)
        view = snapshot(self.gateway.xhs, "owner")
        self.assertEqual(view["interaction"], "restricted")
        self.assertEqual(view["revision"], 1)
        self.assertNotIn("SECRET", json.dumps(view))
        preview = await self.command("quota", "1", "4")
        token = re.search(r"confirm ([0-9a-f]{10})", preview)[1]
        await self.gateway.xhs.dispatch(self.runtime, self.msg, self.owner,
                                        ("/xhs", "interact", "confirm", token), None)
        self.assertEqual(snapshot(self.gateway.xhs, "owner")["known_limit"], 4)
        await self.command("budget", "6")
        self.assertEqual(snapshot(self.gateway.xhs, "owner")["budget"], 6)
        await self.command("disable")
        self.assertTrue(self.event.applied)
        self.assertFalse(snapshot(self.gateway.xhs, "owner")["enabled"])

    async def test_stale_and_forged(self):
        self.runtime.authorize = lambda _: None
        await self.command("disable")
        self.assertFalse(self.event.applied)
        self.assertTrue(self.gateway.xhs.enabled())
        forged = SettingsRequest("b" * 32, "xhs", ("publish", "confirm"), "enable")
        with self.assertRaises(ValueError):
            await apply(self.gateway, self.runtime, self.msg, self.owner, "owner",
                        forged, DesktopSettingEvent())
        self.owner.role = Role.ADMIN
        with self.assertRaises(PermissionError):
            await self.command("disable")
