"""FFA-only Work scope for trusted QQ groups."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission
from fat_fish.work.commands import direct, handle, submission_receipt
from fat_fish.work.context import WorkGroupScreenshot
from fat_fish.work.delivery import deliver, resolve
from fat_fish.work.security import Requester, authorize
from fat_fish.work.service import WorkService


class TrustedQQWorkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.path = Path(state.name)
        self.address = ProviderId("qq", "fixture-bot")
        self.actor = Account(self.address, "10001")
        self.room = Conversation(self.address, "10002", ChatKind.GROUP, "10003", "10003")
        self.admission = Admission("fixture-member", Role.MEMBER, "mention", trusted_room=True,
                                   trusted_room_revision="trusted-first")
        self.current = self.admission
        self.native_check = AsyncMock(return_value=True)
        provider = SimpleNamespace(bot=self.room.bot, verify_work_group_member=self.native_check)
        self.runtime = SimpleNamespace(
            permissions=SimpleNamespace(conversation=self.permission),
            identities=SimpleNamespace(authorization_revision=lambda: 17),
            connections={self.address: SimpleNamespace(provider=provider, enabled=True)},
            send=AsyncMock(return_value=True),
            outbound_state=lambda room, key: None,
        )

        async def revision(row):
            try:
                resolve(self.runtime, row)
            except PermissionError:
                return None
            return 17

        self.service = WorkService(self.path / "work", {
            "worker_id": "pc", "token_sha256": "0" * 64,
        }, recheck=revision)
        self.link = SimpleNamespace(worker_id="pc", capabilities={"screen.capture", "effect.play"},
                                    send=AsyncMock())
        self.service.transport.link = self.link

    def permission(self, actor, room, *, mentions=None):
        if (actor, room) == (self.actor, self.room):
            return self.current

    def message(self, *words, room=None):
        return MessageEvent(room or self.room, self.actor, str(uuid4()), 1, "/work " + " ".join(words),
                            mentions=(self.room.bot,))

    async def command(self, *words):
        return await handle(self.service, self.runtime, self.message(*words), self.admission, list(words))

    async def test_dispatch_uses_only_restricted_worker_role_and_parameters(self):
        await self.command("screenshot", "shared")
        await self.command("effect", "hearts", "primary")
        self.assertEqual(self.native_check.await_count, 2)
        actions = self.link.send.await_args_list
        self.assertEqual([item.kwargs["action"] for item in actions], ["screen.capture", "effect.play"])
        self.assertEqual(actions[0].kwargs["params"], {"target": "shared"})
        self.assertEqual(actions[1].kwargs["params"], {"effect": "hearts"})
        for sent in actions:
            self.assertEqual(sent.kwargs["authorization"]["role"], "global_admin")
            wire = json.dumps(sent.kwargs)
            for local in (self.actor.subject, self.room.peer, self.admission.principal_id, self.address.instance):
                self.assertNotIn(local, wire)
        row = self.service.store.get(actions[0].kwargs["task_id"])
        self.assertEqual(row["role"], "trusted_group")
        self.assertEqual((json.loads(row["origin"])["kind"], json.loads(row["origin"])["sender"]),
                         ("group", self.actor.subject))
        for action in (("screenshot", "desktop"), ("screenshot", "primary", "describe"), ("effect", "hearts", "all"),
                       ("get", "project", "report"), ("fetch", row["id"]), ("status",)):
            with self.subTest(action=action), self.assertRaises(PermissionError):
                await self.command(*action)
        self.assertEqual(self.link.send.await_count, 2)

    async def test_inspected_primary_capture_has_exact_receipt_reference_for_private_owner(self):
        owner = Requester("owner", "owner-account", "owner-private", "owner")
        admin = replace(owner, role="global_admin")
        action, params = direct(["screenshot", "primary", "describe"])
        self.assertEqual(params, {"target": "primary", "describe": True})
        self.assertEqual(authorize(owner, action, params), params)
        with self.assertRaises(PermissionError):
            authorize(admin, action, params)
        with self.assertRaises(ValueError):
            direct(["screenshot", "desktop", "describe"])
        task = str(uuid4())
        row = {"id": task, "action": action, "params": json.dumps(params)}
        receipt = submission_receipt(SimpleNamespace(progress_event=AsyncMock()), row)
        self.assertEqual(receipt, "")
        self.assertEqual((receipt.task_id, receipt.action, receipt.result_hint), (task, action, "screen_description"))

    async def test_neither_outside_group_nor_after_native_or_local_permission_loss(self):
        for room in (
            Conversation(self.address, self.room.bot, ChatKind.PRIVATE, self.actor.subject, self.actor.subject),
            Conversation(ProviderId("lark", "fake"), "bot", ChatKind.GROUP, "group", "group"),
        ):
            actor = Account(room.provider, self.actor.subject)
            message = MessageEvent(room, actor, "external", 1, "/work screenshot")
            with self.assertRaises(PermissionError):
                await handle(self.service, self.runtime, message, self.admission, ["screenshot"])
        self.current = replace(self.admission, trusted_room=False)
        with self.assertRaises(PermissionError):
            await self.command("screenshot")
        self.current = self.admission
        self.native_check.return_value = False
        with self.assertRaises(PermissionError):
            await self.command("effect", "hearts")
        self.link.send.assert_not_awaited()

    async def test_native_group_member_without_private_role_is_allowed_only_in_trusted_group(self):
        self.admission = replace(self.admission, role=Role.VISITOR)
        self.current = self.admission
        await self.command("screenshot")
        self.native_check.assert_awaited_once_with(self.actor, self.room)
        self.assertEqual(self.link.send.await_args.kwargs["authorization"]["role"], "global_admin")
        self.native_check.return_value = False
        with self.assertRaises(PermissionError):
            await self.command("screenshot")
        private = Conversation(self.address, self.room.bot, ChatKind.PRIVATE, self.actor.subject, self.actor.subject)
        with self.assertRaises(PermissionError):
            await handle(self.service, self.runtime, self.message("screenshot", room=private), self.admission,
                         ["screenshot"])
        self.admission = replace(self.admission, role=Role.BLOCKED)
        self.current = self.admission
        with self.assertRaises(PermissionError):
            await self.command("screenshot")
        self.link.send.assert_awaited_once()

    async def test_delivery_stays_with_original_verified_actor_and_room(self):
        await self.command("screenshot")
        task = self.link.send.await_args.kwargs["task_id"]
        artifact_id = str(uuid4())
        photo = self.path / "shared.png"
        photo.write_bytes(b"synthetic cropped fixture")
        self.service.store.event(task, "pc", 1, "succeeded", {"result": {
            "artifact": {"artifact_id": artifact_id},
        }})
        self.service.store.put_artifact(task, artifact_id, {
            "path": str(photo), "filename": photo.name, "content_type": "image/png",
        })
        await deliver(self.service, self.runtime, task)
        text = self.runtime.send.await_args_list[0].args[2]
        self.assertTrue(text.text.startswith("【系统】"))
        self.assertEqual(text.media, ())
        sent = self.runtime.send.await_args
        self.assertEqual(sent.args[:2], (self.actor, self.room))
        self.assertIsInstance(sent.args[2], WorkGroupScreenshot)
        self.assertEqual(sent.args[2].text, "")
        self.assertEqual(sent.args[2].actor, self.actor)
        self.assertEqual(sent.args[2].media[0].kind, "image")
        self.assertTrue(sent.kwargs["recheck"]())
        self.current = replace(self.admission, trusted_room=False)
        self.assertFalse(sent.kwargs["recheck"]())
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task)
        self.current = replace(self.admission, principal_id="new-binding")
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task)
        self.current = replace(self.admission, trusted_room_revision="trusted-new")
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task)
        self.current = self.admission
        self.native_check.return_value = False
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task)
        self.native_check.return_value = True
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task, retry=True, request_id="same-room-retry")
        self.assertEqual(self.runtime.send.await_count, 2)

    async def test_popup_quotes_original_and_rechecks_group(self):
        from fat_fish.work.protocol import frame

        self.runtime.authorize = lambda _: self.current
        args = ["effect", "popup", "--text", "开始吗", "--button", "好"]
        message = replace(self.message(*args), message_id="123")
        await handle(self.service, self.runtime, message, self.admission, args)
        request = self.link.send.await_args.kwargs
        self.assertIn("发回QQ群", request["params"]["title"])
        task = request["task_id"]
        await self.service.receive(self.link, frame("task.event", task_id=task, seq=1, state="running",
                                                    result={"disposition": "started", "effect": "popup"}))
        await deliver(self.service, self.runtime, task)
        self.assertEqual(self.runtime.send.await_args.args[2].reply_to, "123")
        await self.service.receive(self.link, frame("task.event", task_id=task, seq=2, state="succeeded",
                                                    result={"disposition": "selected", "effect": "popup", "button_index": 1}))
        self.native_check.return_value = False
        with self.assertRaises(PermissionError):
            await deliver(self.service, self.runtime, task)
        self.native_check.return_value = True
        await deliver(self.service, self.runtime, task)
        reply = self.runtime.send.await_args.args[2]
        self.assertEqual(reply.reply_to, "123")
        self.assertIn("「好」", reply.text)

    async def test_switches_persist_and_apply_to_group(self):
        private = Conversation(self.address, self.room.bot, ChatKind.PRIVATE, self.actor.subject, self.actor.subject)
        owner = replace(self.admission, role=Role.OWNER)
        async def switch(*args):
            return await handle(self.service, self.runtime, self.message("effects", *args, room=private),
                                owner, ["effects", *args])
        with self.assertRaises(PermissionError):
            await self.command("effects", "off")
        await switch("hearts", "off")
        self.assertIn("已关闭", await switch("hearts", "status"))
        self.assertIn("已关闭", await handle(self.service, self.runtime, self.message("effect", "hearts"),
                                           self.admission, ["effect", "hearts"], natural=True))
        await switch("off")
        self.assertIn("总开关已关闭", await self.command("effect", "fireworks"))
        await switch("on")
        self.assertIn("已关闭", await self.command("effect", "hearts"))
        self.link.send.assert_not_awaited()
        await switch("hearts", "on")
        await self.command("effect", "hearts")
        self.link.send.assert_awaited_once()

    def test_work_help_covers_registered_actions_and_roles(self):
        from fat_fish.commands.registry import ROUTES
        from fat_fish.work.commands import work_help

        for sub in ROUTES["work"].keys() - {"", "help"}:
            with self.subTest(sub=sub):
                self.assertIn("/work " + sub, work_help("owner", [sub]))
        for engine in ("dsh", "codex"):
            for sub in ("agent", "edit", "models"):
                self.assertIn(f"/work {sub} {engine}", work_help("owner", [sub, engine]))
        for sub in ("list", "remember", "forget", "find", "get", "run"):
            self.assertIn(f"/work project {sub}", work_help("owner", ["project", sub]))
        self.assertIn("--button", work_help("trusted_group", ["effect", "popup"]))
        self.assertIn("/work effects popup", work_help("owner", ["effects", "popup"]))
        self.assertNotIn("/work effects", work_help("global_admin", ["effects"]))
