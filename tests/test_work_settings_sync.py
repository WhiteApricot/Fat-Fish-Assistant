"""Work v1 device preferences over real loopback WebSockets, without a local Worker."""
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiohttp import ClientSession, WSServerHandshakeError, WSMsgType

from fat_fish.commands.registry import Command, is_lookup
from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.gateway import desktop_scope, desktop_work
from fat_fish.gateway.desktop_settings import desktop_local_setting
from fat_fish.permissions.service import Admission
from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.work.commands import handle, work_help
from fat_fish.work.protocol import PATH, SETTING_KEYS, device_settings, frame
from fat_fish.work.transport import WorkTransport


def change(key="screen.capture", value="off", revision="a"*32):
    return SettingsRequest.parse(dict(id=uuid4().hex, section="chat", action="work-feature",
                                      values=[key, value, revision], created_at=time.time()))


def report(connection, *, revision="a"*32, enabled=True, available=True, **fields):
    feature = dict(key="screen.capture", label="屏幕截图", group="屏幕", enabled=enabled, available=available)
    return frame("device.settings", connection_id=connection, revision=revision,
                 features=[feature], paused=False, **fields)


class WorkSettingsContractTests(unittest.TestCase):
    def test_only_documented_switches_and_exact_fields(self):
        packet = report(str(uuid4()))
        self.assertEqual(set(device_settings(packet)), {"paused", "features", "revision"})
        schema = json.loads((Path(__file__).resolve().parents[1] / "protocol" / "work" / "v1" /
                             "envelope.schema.json").read_text("utf8"))
        self.assertEqual(set(schema["$defs"]["featureKey"]["enum"]), SETTING_KEYS)
        row, = packet["features"]
        for item in [dict(row, extra="secret"), dict(row, enabled=1), dict(row, available=0),
                     dict(row, key="token"), dict(row, key="script.path"), dict(row, group="x"*49),
                     dict(row, label=""), dict(row, label="a\nb")]:
            with self.assertRaises(ValueError):
                device_settings(dict(packet, features=[item]))
        for extra in [dict(features=[row, row]), dict(features="bad"), dict(accepted=True), dict(reply_to="x"),
                      dict(reply_to=str(uuid4()), accepted=1), dict(paused=1), dict(revision="A"*32),
                      dict(version=True), dict(message_id=0), dict(connection_id="x"),
                      dict(script="x"), dict(path="x"), dict(authorization={})]:
            with self.assertRaises(ValueError):
                device_settings(dict(packet, **extra))
        for key in ("", "script.path", "authorization", "connection", "paused", "work-start"):
            with self.assertRaises(ValueError):
                change(key)
        for value, revision in [("true", "a"*32), ("on", "b"*31), ("on", "A"*32)]:
            with self.assertRaises(ValueError):
                change(value=value, revision=revision)


class WorkSettingsSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.revoked = False
        self.owner = "owner"
        self.key = hashlib.sha256(b"fixture").hexdigest()
        self.transport = WorkTransport("test", self.key, AsyncMock(), AsyncMock(), AsyncMock(),
                                       revoked=lambda: self.revoked, current_credential=lambda: self.key)
        port = await self.transport.start(0, None)
        self.addAsyncCleanup(self.transport.close)
        self.client = ClientSession()
        self.addAsyncCleanup(self.client.close)
        self.endpoint = f"http://127.0.0.1:{port}{PATH}"
        self.runtime = NS(identities=NS(owner_account=lambda: self.owner, principal_id=lambda _: "principal"))
        store = NS(active_for=lambda *a, **kw: iter(()))
        self.gateway = NS(_work_service=NS(transport=self.transport, store=store), path=Path("test/private/ffa.json"))
        self.enterContext(patch.object(desktop_work.effects, "effect_settings", return_value={}))
        self.enterContext(patch.object(desktop_work, "local_running", return_value=False))

    async def connect(self, *, sync=True):
        ws = await self.client.ws_connect(self.endpoint, headers={"Authorization": "Bearer fixture"})
        self.addAsyncCleanup(ws.close)
        caps = ["settings.sync"] if sync else ["device.status"]
        await ws.send_json(frame("hello", worker_id="test", capabilities=caps))
        reply = await ws.receive_json(timeout=3)
        self.assertEqual(reply.get("capabilities"), caps if sync else None)
        return ws, reply["connection_id"]

    async def publish(self, ws, connection, packet):
        await ws.send_json(packet)
        ping = frame("heartbeat", connection_id=connection)
        await ws.send_json(ping)
        self.assertEqual((await ws.receive_json(timeout=3))["reply_to"], ping["message_id"])

    def apply(self, request):
        return desktop_local_setting(self.gateway, self.runtime, request, "owner", "principal", None)

    def settings(self):
        return desktop_work.snapshot(self.gateway).get("settings")

    async def slash(self, *args, role=Role.OWNER, group=False, natural=False, platform="qq"):
        provider = ProviderId(platform, "fixture")
        actor = Account(provider, "user")
        kind, peer = (ChatKind.GROUP, "group") if group else (ChatKind.PRIVATE, actor.subject)
        room = Conversation(provider, "bot", kind, peer, peer)
        message = MessageEvent(room, actor, str(uuid4()), 1, "/work " + " ".join(args))
        admission = Admission("principal", role, "all", trusted_room=group, trusted_room_revision="room")
        self.runtime.authorize = lambda _: admission
        return await handle(self.gateway._work_service, self.runtime, message, admission, list(args), natural=natural)

    async def test_owner_private_feature_commands_use_live_ack_and_revision(self):
        self.assertIn("尚未收到", await self.slash("features"))
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection))
        self.assertIn("screen.capture", await self.slash("features", platform="lark"))
        self.assertIn("已开启", await self.slash("feature", "screen.capture", "status"))
        self.assertIn("screen.capture", work_help("owner", ["features"]))
        self.assertNotIn("screen.capture", work_help("global_admin", ["features"]))
        self.assertTrue(is_lookup(Command("work", ("features",))))
        self.assertTrue(is_lookup(Command("work", ("features", "screen.capture", "status"))))
        self.assertFalse(is_lookup(Command("work", ("features", "screen.capture", "off"))))
        for target, accepted, current, updated in [("off", False, "a", "a"), ("off", True, "a", "b"),
                                                  ("on", True, "b", "c")]:
            result = asyncio.create_task(self.slash("features", "screen.capture", target))
            request = await ws.receive_json(timeout=3)
            self.assertEqual((request["key"], request["enabled"], request["revision"]),
                             ("screen.capture", target == "on", current*32))
            await ws.send_json(report(connection, revision=updated*32, enabled=not accepted or target == "on",
                                      accepted=accepted, reply_to=request["message_id"]))
            self.assertIn("设备已确认" if accepted else "设备未确认", await result)
            self.assertEqual(self.settings()["revision"], updated*32)

    async def test_features_are_private_explicit_and_only_configure_available_keys(self):
        ws, connection = await self.connect()
        packet = report(connection)
        template = packet["features"][0]
        packet["features"] = [dict(template, key=key, available=False) for key in sorted(SETTING_KEYS)]
        await self.publish(ws, connection, packet)
        listing = await self.slash("features")
        self.assertEqual(listing.count("不可用"), len(SETTING_KEYS) + 1)
        for key in SETTING_KEYS:
            self.assertIn(key, listing)
        for options in (dict(role=Role.ADMIN), dict(role=Role.MEMBER), dict(group=True)):
            for args in [("features",), ("features", "screen.capture", "on")]:
                with self.assertRaises(PermissionError):
                    await self.slash(*args, **options)
        self.assertIn("直接发送", await self.slash("features", "screen.capture", "on", natural=True))
        self.assertIn("不可用", await self.slash("features", "screen.capture", "on"))
        self.assertIn("主人私聊", await self.slash("features", "script.path", "off"))
        self.assertIsNone(self.transport.link.pending_settings)

    async def test_owner_ack_must_match_request_and_updated_projection(self):
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection))
        self.assertEqual(self.settings(), device_settings(report(connection)))
        self.settings()["features"][0]["enabled"] = False
        self.assertTrue(self.settings()["features"][0]["enabled"])
        operation = asyncio.create_task(self.apply(change()))
        request = await ws.receive_json(timeout=3)
        self.assertEqual(request, frame("device.configure", connection_id=connection, message_id=request["message_id"],
                                        revision="a"*32, key="screen.capture", enabled=False))
        self.assertIsInstance(await self.apply(change()), LockedSetting)
        await self.publish(ws, connection, report(connection, accepted=True, reply_to=str(uuid4())))
        self.assertFalse(operation.done())
        await ws.send_json(report(connection, revision="b"*32, enabled=False,
                                  accepted=True, reply_to=request["message_id"]))
        self.assertIn("已确认", await operation)
        self.assertFalse(self.settings()["features"][0]["enabled"])
        self.assertIsInstance(await self.apply(change()), LockedSetting)
        self.owner = "new"
        self.assertIsInstance(await self.apply(change(value="on", revision="b"*32)), LockedSetting)
        await self.publish(ws, connection, frame("capabilities.changed", connection_id=connection, capabilities=[]))
        self.assertIsNone(self.settings())

    async def test_linux_reports_remote_status_without_local_controls(self):
        with patch.object(desktop_work, "os", NS(name="posix", environ={})):
            self.assertEqual(desktop_work.snapshot(self.gateway)["status"], "等待 Windows 设备连接")
            ws, connection = await self.connect()
            await self.publish(ws, connection, report(connection))
            view = desktop_work.snapshot(self.gateway)
            self.assertEqual(view["status"], "Windows 设备已连接")
            self.assertFalse(view["canStart"] or view["canStop"] or view["canRestart"])
            self.assertEqual(view["settings"], device_settings(report(connection)))

    async def test_member_and_global_admin_cannot_configure_paired_device(self):
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection))
        for role in (Role.ADMIN, Role.MEMBER):
            with patch.object(desktop_scope, "_identity", return_value=("user", role)):
                with self.assertRaises(PermissionError):
                    await desktop_scope.member_apply(self.gateway, self.runtime, "user", change(), lambda: True)
        self.assertIsNone(self.transport.link.pending_settings)
        operation = asyncio.create_task(self.apply(change()))
        request = await ws.receive_json(timeout=3)
        self.owner = "changed"
        await ws.send_json(report(connection, enabled=False, revision="b"*32,
                                  accepted=True, reply_to=request["message_id"]))
        self.assertIsInstance(await operation, LockedSetting)

    async def test_denied_unavailable_and_inconsistent_replies(self):
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection, available=False))
        self.assertIsInstance(await self.apply(change()), LockedSetting)
        await self.publish(ws, connection, report(connection, revision="b"*32))
        for accepted in (False, True):
            operation = asyncio.create_task(self.apply(change(revision="b"*32)))
            request = await ws.receive_json(timeout=3)
            await ws.send_json(report(connection, revision="b"*32, accepted=accepted, reply_to=request["message_id"]))
            self.assertIsInstance(await operation, LockedSetting)
        self.revoked = True
        self.assertIsNone(self.settings())
        self.assertIsInstance(await self.apply(change(revision="b"*32)), LockedSetting)
        self.revoked = False
        self.key = "a"*64
        self.assertIsNone(self.settings())

    async def test_timeout_and_replacement_never_report_success(self):
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection))
        self.assertFalse(await self.transport.configure_feature("screen.capture", False, "a"*32, lambda: True,
                                                                 timeout=.05))
        request = await ws.receive_json(timeout=3)
        await self.publish(ws, connection, report(connection, revision="b"*32, enabled=False,
                                                   accepted=True, reply_to=request["message_id"]))
        self.assertIsNone(self.settings())
        await self.publish(ws, connection, report(connection))
        operation = asyncio.create_task(self.apply(change()))
        await ws.receive_json(timeout=3)
        other, newer = await self.connect()
        self.assertNotEqual(connection, newer)
        self.assertIsInstance(await asyncio.wait_for(operation, 2), LockedSetting)
        self.assertIsNone(self.settings())
        await self.publish(other, newer, report(newer))
        await other.close()
        self.assertIsNone(self.settings())

    async def test_old_worker_and_invalid_settings_never_project_privileged_fields(self):
        with self.assertRaises(WSServerHandshakeError):
            await self.client.ws_connect(self.endpoint, headers={"Authorization": "Bearer wrong"})
        ws, connection = await self.connect(sync=False)
        self.assertIsNone(self.settings())
        self.assertIsInstance(await self.apply(change()), LockedSetting)
        await self.publish(ws, connection, frame("heartbeat", connection_id=connection, reply_to=str(uuid4())))
        await ws.send_json(report(connection))
        self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
        ws, connection = await self.connect()
        await self.publish(ws, connection, report(connection))
        await ws.send_json(dict(report(connection), path="untrusted"))
        self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
        self.assertIsNone(self.settings())
