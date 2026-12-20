import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from fat_fish.adapters.onebot_files import (
    PrivateFiles, native_private_file_endpoint, native_work_file_command, private_attachment, qq_https,
    receive_private_file, standalone_private_file, upload_private_file,
)
from fat_fish.commands.confirmation import PendingActions
from fat_fish.communication.model import (
    Account, ChatKind, Conversation, Media, MessageEvent, NativeReplyReceipt, NotSubmitted, Outgoing, ProviderId,
)
from fat_fish.core.identity import Role
from fat_fish.gateway.chat_turn import ChatTurns, Superseded
from fat_fish.permissions.service import Admission
from fat_fish.work.approvals import ApprovalPreview, decide, decide_computer, preview
from fat_fish.work.artifacts import ArtifactReceiver, prune_completed
from fat_fish.work.commands import describe, direct, handle
from fat_fish.work.overwrite import decide_overwrite, preview_overwrite
from fat_fish.work.patches import decide_patch, preview_patch, verified_patch
from fat_fish.work.protocol import decode, frame
from fat_fish.work.security import Requester, authorize
from fat_fish.work.service import WorkService
from fat_fish.work.store import WorkStore
from fat_fish.work.transport import Link


def incoming(kind=ChatKind.PRIVATE):
    provider = ProviderId("qq", "test")
    return MessageEvent(Conversation(provider, "bot", kind, "peer", "test"),
                        Account(provider, "peer"), "message", 0.0, "/work status")


class WorkPermissionsTests(unittest.TestCase):
    def test_task_failure_explains_shared_screenshot_and_effect_without_internal_codes(self):
        row = {"id": "fixture", "role": "owner", "action": "file.get", "state": "failed",
               "result": None, "code": "target_missing"}
        owner = describe(row, details=True)
        self.assertIn("找不到指定文件", owner)
        self.assertNotIn("target_missing", owner)
        for role in ("global_admin", "trusted_group"):
            with self.subTest(role=role):
                image = describe({**row, "role": role, "action": "screen.capture"}, details=True)
                self.assertIn("找不到已登记的共享窗口", image)
                self.assertIn("让主人打开", image)
                self.assertNotIn("target_missing", image)
                effect = describe({**row, "role": role, "action": "effect.play", "code": "render_failed"},
                                  details=True)
                self.assertIn("电脑未能显示彩蛋", effect)
                self.assertNotIn("render_failed", effect)
                unknown = describe({**row, "role": role, "action": "screen.capture",
                                    "code": r"unrecognized_C:\private\settings"}, details=True)
                self.assertIn("电脑没有提供明确原因", unknown)
                self.assertNotIn("unrecognized", unknown)
                self.assertNotIn("settings", unknown)

    def test_task_result_uses_human_labels_and_keeps_relative_targets_available(self):
        row = {"id": "fixture", "role": "owner", "action": "agent.run", "state": "succeeded", "code": None}
        result = {"summary": "已核对测试。\n本机位置 C:\\private\\example", "can_continue": True,
                  "status": "queued", "reason": "driver_internal_configuration"}
        rendered = describe({**row, "result": json.dumps(result)}, details=True)
        self.assertIn("已核对测试", rendered)
        self.assertIn("可在对应应用中继续", rendered)
        self.assertIn("排队中", rendered)
        for raw in ("summary", "can_continue", "driver_internal_configuration", "C:\\private"):
            self.assertNotIn(raw, rendered)
        targets = describe({**row, "action": "screen.list",
                            "result": json.dumps({"targets": ["primary", "display:2", "shared", "notes"]})},
                           details=True)
        self.assertIn("主显示器（primary）", targets)
        self.assertIn("显示器 2（display:2）", targets)
        self.assertIn("共享窗口（shared）", targets)
        self.assertNotIn('"targets"', targets)

    def test_private_only_and_exact_admin_capabilities(self):
        admin = Requester.from_admission(Admission("p", Role.ADMIN, "all"), incoming())
        self.assertEqual({"target": "shared"}, authorize(admin, "screen.capture", {}))
        self.assertEqual({"effect": "hearts"}, authorize(admin, "effect.play", {"effect": "hearts"}))
        for action, args in (("screen.capture", {"target": "desktop"}), ("screen.capture", {"target": "shared", "raw": True}),
                             ("effect.play", {"effect": "hearts", "target": "other"}), ("file.get", {}),
                             ("device.status", {}), ("agent.run", {}), ("screen.list", {})):
            with self.subTest(action=action, args=args), self.assertRaises(PermissionError):
                authorize(admin, action, args)
        for role in (Role.BLOCKED, Role.VISITOR, Role.MEMBER):
            with self.assertRaises(PermissionError):
                Requester.from_admission(Admission("p", role, "all"), incoming())
        with self.assertRaises(PermissionError):
            Requester.from_admission(Admission("p", Role.OWNER, "all"), incoming(ChatKind.GROUP))

    def test_action_arguments_and_file_origin(self):
        self.assertEqual("lab", direct(["agent", "dsh", "app", "lab", "检查"])[1]["workspace_id"])
        self.assertEqual(("file.list", {"root": "files", "path": "report archive"}),
                         direct(["list", "files", "report", "archive"]))
        self.assertEqual("files", direct(["get", "files", "sample", "file.txt"])[1]["root"])
        self.assertEqual("https://download.qq.com/file", str(qq_https("https://download.qq.com/file")))
        for url in ("http://download.qq.com/file", "https://127.0.0.1/file",
                    "https://qq.com.example.com/file", "https://qq.com:9999/file",
                    "https://user@download.qq.com/file"):
            with self.assertRaises(NotSubmitted):
                qq_https(url)
        with self.assertRaises(ValueError):
            decode('{"version":1,"version":1,"type":"hello"}')

    def test_effect_targets_are_explicit_and_only_available_to_owner(self):
        owner = Requester.from_admission(Admission("owner", Role.OWNER, "all"), incoming())
        admin = Requester.from_admission(Admission("admin", Role.ADMIN, "all"), incoming())
        self.assertEqual({"effect": "hearts"}, authorize(admin, "effect.play",
                                                        {"effect": "hearts", "target": "primary"}))
        for target in ("all", "display:2"):
            action, params = direct(["effect", "hearts", target])
            self.assertEqual({"effect": "hearts", "target": target}, authorize(owner, action, params))
            with self.assertRaises(PermissionError):
                authorize(admin, action, params)
        with self.assertRaises(ValueError):
            direct(["effect", "hearts", "display:0"])


class WorkStoreTests(unittest.TestCase):
    def test_retention_uses_completion_age_and_managed_paths(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            downloads, uploads = root / "downloads", root / "uploads"
            downloads.mkdir()
            uploads.mkdir()
            store = WorkStore(root / "work.sqlite")
            owner = Requester("p", "a", "r", "owner")
            files = []
            for index, state in enumerate(("succeeded", "running", "outcome_unknown", "succeeded", "succeeded")):
                row, _ = store.create(str(index), owner, "pc", "file.get", {}, {})
                task, artifact = row["id"], str(uuid4())
                path = (root if index == 4 else downloads) / f"{task}.{artifact}.bin"
                path.write_bytes(b"fixture")
                with patch("fat_fish.work.store.time.time", return_value=100):
                    store.put_artifact(task, artifact, {"path": str(path)})
                with patch("fat_fish.work.store.time.time", return_value=400 if index == 3 else 200):
                    store.event(task, "pc", 1, state, {})
                if state == "succeeded":
                    store.settle_delivery(store.pending_delivery(task))
                files.append((task, artifact, path))
            self.assertEqual(1, prune_completed(store, downloads, uploads, 250))
            task, artifact, path = files[0]
            self.assertFalse(path.exists())
            self.assertIsNone(store.artifact(task, artifact))
            self.assertTrue(store.artifact(task, artifact, include_expired=True)["expired"])
            self.assertEqual("succeeded", store.get(task)["state"])
            self.assertTrue(all(item[2].is_file() for item in files[1:]))
            self.assertEqual(1, prune_completed(store, downloads, uploads, 450))
            self.assertEqual(0, prune_completed(store, downloads, uploads, 450))

    def test_fencing_order_duplicates_and_artifact_validation(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            store = WorkStore(root / "work.sqlite")
            owner = Requester("p", "a", "r", "owner")
            row, fresh = store.create("message", owner, "pc", "file.get", {"root": "a"}, {})
            self.assertTrue(fresh)
            again, fresh = store.create("message", owner, "pc", "file.get", {"root": "b"}, {})
            self.assertFalse(fresh)
            self.assertEqual(row["id"], again["id"])
            self.assertEqual((0, False), store.event(row["id"], "pc", 2, "running", {}))
            self.assertEqual((1, True), store.event(row["id"], "pc", 1, "running", {}))
            self.assertEqual((1, False), store.event(row["id"], "pc", 1, "failed", {}))
            self.assertEqual((2, True), store.event(row["id"], "pc", 2, "succeeded", {}))
            self.assertEqual((2, False), store.event(row["id"], "pc", 3, "failed", {}))
            self.assertEqual([], store.list_for(replace(owner, role="global_admin")))
            receiver = ArtifactReceiver(root / "parts", store)
            transfer, artifact = str(uuid4()), str(uuid4())
            args = dict(task_id=row["id"], transfer_id=transfer, artifact_id=artifact,
                        filename="report.txt", size=4, sha256=hashlib.sha256(b"text").hexdigest(),
                        content_type="text/plain")
            item, state = receiver.offer(args)
            self.assertEqual("receiving", state)
            packet = UUID(transfer).bytes + bytes(8) + b"text"
            self.assertEqual(4, receiver.append(packet)[1].offset)
            self.assertEqual(4, receiver.append(packet)[1].offset)
            with self.assertRaises(ValueError):
                receiver.append(packet[:-4] + b"swap")
            self.assertEqual(b"text", receiver.commit(args).target.read_bytes())
            self.assertEqual("ready", receiver.offer(args)[1])


class WorkApprovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = incoming()
        self.admission = Admission("p", Role.OWNER, "all")
        self.owner = Requester.from_admission(self.admission, self.message)
        self.pending = PendingActions()
        self.actor = self.owner.principal, self.owner.account
        self.scope = self.owner.conversation
        self.verified = False
        self.runtime = SimpleNamespace(
            authorize=lambda message: self.admission,
            permissions=SimpleNamespace(conversation=lambda actor, room: self.admission),
            identities=SimpleNamespace(authorization_revision=lambda: 7),
            send=AsyncMock(side_effect=self.send),
        )

    async def send(self, actor, room, preview_message, operation, *, proactive, recheck, after_submit):
        self.assertTrue(recheck())
        self.assertIsInstance(preview_message, ApprovalPreview)
        if self.verified:
            after_submit(NativeReplyReceipt("47", True))

    async def test_native_computer_preview_uses_owner_words_and_no_project(self):
        service = SimpleNamespace(submit=AsyncMock(return_value={"id": "task", "state": "queued"}))
        self.verified = True
        await handle(service, self.runtime, self.message, self.admission,
                     ["computer", "--native", "expanded goal"], pending_actions=self.pending,
                     natural=True, original_text="原始要求")
        service.submit.assert_not_awaited()
        operation, pending = self.pending.consume_latest(self.actor, self.scope)
        self.assertEqual("work-computer", operation)
        await decide_computer(service, self.runtime, self.message, self.admission, pending, approved=True)
        params = service.submit.await_args.args[3]
        self.assertTrue(service.submit.await_args.args[4].natural)
        self.assertEqual(params["goal"], "原始要求")
        self.assertEqual(params["mode"], "app")
        self.assertEqual(params["workspace_id"], "@official-cua")
        self.assertTrue(params["computer_use"])

    async def test_native_computer_requires_verified_preview_and_original_qq_owner(self):
        service = SimpleNamespace(submit=AsyncMock(return_value={"id": "task", "state": "queued"}))
        args = ["computer", "--native", "Read an open file"]
        original = replace(self.message, message_id="-2407", text="/work " + " ".join(args))
        confirmation = replace(self.message, message_id="2408", text="/confirm")
        denied = await handle(service, self.runtime, original, self.admission, args)
        self.assertIn("QQ 主人私聊", denied)
        rejected = await handle(service, self.runtime, original, self.admission, args, pending_actions=self.pending)
        self.assertIn("未收到平台回执", rejected)
        self.assertIsNone(self.pending.peek(self.actor, self.scope))
        self.verified = True
        await handle(service, self.runtime, original, self.admission, args, pending_actions=self.pending)
        service.submit.assert_not_awaited()
        operation, pending = self.pending.consume_latest(self.actor, self.scope)
        self.assertEqual("work-computer", operation)
        self.assertIn("已取消", await decide_computer(service, self.runtime, self.message, self.admission,
                                                      pending, approved=False))
        stale = ("source", "workspace", "editor", "goal", "original", False)
        self.assertIn("已失效", await decide_computer(service, self.runtime, confirmation, self.admission,
                                                       stale, approved=True))
        service.submit.assert_not_awaited()
        await decide_computer(service, self.runtime, confirmation, self.admission, pending, approved=True)
        owner, source, action, params, origin = service.submit.await_args.args
        self.assertEqual((self.owner, original.event_id, "agent.run", "qq"), (owner, source, action, origin.platform))
        self.assertEqual(origin.native_message_id, original.message_id)
        self.assertEqual({"computer_use": True, "goal": "Read an open file",
                          "engine": "dsh", "mode": "app", "workspace_id": "@official-cua"}, params)
        self.assertEqual(authorize(owner, action, params), params)
        for change in ({"mode": "background"}, {"workspace_id": "lab"}, {"engine": "codex"}, {"extra": True}):
            with self.assertRaises(PermissionError):
                authorize(owner, action, dict(params, **change))

    async def test_worker_request_binds_digest_and_controls_use_latest_request_id(self):
        room = self.message.conversation
        origin = dict(platform="qq", instance=room.provider.instance, bot=room.bot, peer=room.peer, thread=room.thread)
        with TemporaryDirectory() as root:
            worker = "pc"
            service = WorkService(Path(root), {"worker_id": worker, "token_sha256": "0" * 64})
            sender = AsyncMock()
            link = SimpleNamespace(worker_id=worker, send=sender)
            service.transport.link = link
            row, _ = service.store.create("source", self.owner, worker, "agent.run", {}, origin)
            request_id = str(uuid4())
            digest = "e" * 64
            result = {"request_id": request_id, "digest": digest, "expires_at": time.time() + 30, "prompt": "Allow?"}
            await service.receive(link, frame("task.event", task_id=row["id"], seq=1,
                                              state="waiting_approval", result=result))
            row = service.store.get(row["id"])
            await preview(service, self.runtime, self.pending, row)
            self.assertIsNone(self.pending.peek(self.actor, self.scope))
            notice = self.runtime.send.await_args.args[2].text
            self.assertTrue(notice.startswith("【系统】电脑任务"))
            self.assertIn("Allow?", notice)
            self.verified = True
            await preview(service, self.runtime, self.pending, row)
            operation, pending = self.pending.consume_latest(self.actor, self.scope)
            self.assertEqual("work-approval", operation)
            wrong = (row["id"], request_id, "f" * 64)
            self.assertIn("变化或过期", await decide(service, self.message, self.admission, wrong, approved=True))
            self.assertEqual(1, sender.await_count)
            await decide(service, self.message, self.admission, pending, approved=False)
            sender.assert_awaited_with("task.approval", task_id=row["id"], request_id=request_id,
                                       digest=digest, approved=False)
            answer_id = str(uuid4())
            await service.receive(link, frame("task.event", task_id=row["id"], seq=2, state="waiting_input",
                                              result={**result, "request_id": answer_id}))
            self.runtime.send = AsyncMock(return_value=True)
            waiting = service.store.get(row["id"])
            await preview(service, self.runtime, self.pending, waiting)
            notice = self.runtime.send.await_args.args[2].text
            self.assertTrue(notice.startswith("【系统】电脑任务"))
            self.assertIn("Allow?", notice)
            self.assertIn("/work answer", notice)
            self.assertIsNone(self.runtime.send.await_args.kwargs["after_submit"])
            await preview(service, self.runtime, self.pending, {**waiting, "result": "{}"})
            notice = self.runtime.send.await_args.args[2].text
            self.assertTrue(notice.startswith("【系统】电脑任务"))
            self.assertIn("过期或不完整", notice)
            with self.assertRaises(ValueError):
                await service.control(self.owner, row["id"], "task.answer", request_id=request_id, answer="Answer")
            await handle(service, self.runtime, self.message, self.admission, ["answer", row["id"], "Answer"])
            sender.assert_awaited_with("task.answer", task_id=row["id"], request_id=answer_id, answer="Answer")

    async def test_apply_requires_full_verified_patch_preview_and_rechecks_exact_bytes(self):
        room = self.message.conversation
        origin = dict(platform="qq", instance=room.provider.instance, bot=room.bot, peer=room.peer, thread=room.thread)
        content = b"diff --git a/demo.txt b/demo.txt\n--- a/demo.txt\n+++ b/demo.txt\n@@ -1 +1 @@\n-a\n+b\n"
        worker_id = "pc"
        with TemporaryDirectory() as root:
            service = WorkService(Path(root), {"worker_id": worker_id, "token_sha256": "0" * 64})
            sender = AsyncMock()
            service.transport.link = SimpleNamespace(worker_id=worker_id, capabilities=["workspace.apply"], send=sender)
            submitted = {"engine": "codex", "mode": "background", "workspace_id": "lab", "edit_workspace": True}
            row, _ = service.store.create("edit-source", self.owner, worker_id, "agent.run", submitted, origin)
            task, artifact = row["id"], str(uuid4())
            digest = hashlib.sha256(content).hexdigest()
            metadata = {"artifact_id": artifact, "sha256": digest, "filename": "codex.patch",
                        "content_type": "text/x-diff", "size": len(content)}
            approved_patch = {"artifact_id": artifact, "workspace_id": "lab", "base_commit": "a" * 40,
                              "sha256": digest}
            service.store.event(task, worker_id, 1, "succeeded", {"result": {"engine": "codex", "artifact": metadata,
                                                                            "patch": approved_patch}})
            reply = await preview_patch(service, self.runtime, self.pending, self.message, self.admission, task)
            self.assertIn("没有可应用", reply)
            path = service.artifacts.path / f"{task}.{artifact}.bin"
            path.write_bytes(content)
            service.store.put_artifact(task, artifact, {**metadata, "path": str(path)})
            saved = service.store.get(task)
            returned = json.loads(saved["result"])
            wrong_engine_result = {**returned, "engine": "dsh"}
            self.assertIsNone(verified_patch(service, {**saved, "result": json.dumps(wrong_engine_result)}))
            dsh_params = json.dumps({**submitted, "engine": "dsh"})
            self.assertEqual(approved_patch, verified_patch(service, {
                **saved, "params": dsh_params, "result": json.dumps(wrong_engine_result),
            })[0])
            shown = []

            async def send(actor, target, outgoing, operation, *, proactive, recheck, after_submit=None):
                self.assertTrue(recheck())
                self.assertEqual((self.message.sender, room), (actor, target))
                shown.append(outgoing)
                if after_submit and self.verified:
                    after_submit(NativeReplyReceipt("72", True))
                return True

            self.runtime.send.side_effect = send
            await preview_patch(service, self.runtime, self.pending, self.message, self.admission, task)
            self.assertIsNone(self.pending.peek(self.actor, self.scope))
            notice = self.runtime.send.await_args.args[2].text
            self.assertTrue(notice.startswith("【系统】"))
            self.verified = True
            await preview_patch(service, self.runtime, self.pending, self.message, self.admission, task)
            self.assertEqual(content, Path(shown[-2].media[0].reference).read_bytes())
            self.assertNotIn(digest, shown[-1].text)
            operation, pending = self.pending.consume_latest(self.actor, self.scope)
            self.assertEqual("work-apply", operation)
            sender.assert_not_awaited()
            path.write_bytes(content.replace(b"+b\n", b"+c\n"))
            reply = await decide_patch(service, self.runtime, self.message, self.admission, pending, approved=True)
            self.assertIn("已变化", reply)
            sender.assert_not_awaited()
            path.write_bytes(content)
            await decide_patch(service, self.runtime, self.message, self.admission, pending, approved=True)
            await decide_patch(service, self.runtime, self.message, self.admission, pending, approved=True)
            sender.assert_awaited_once()
            self.assertEqual(("task.submit",), sender.await_args.args)
            self.assertEqual("workspace.apply", sender.await_args.kwargs["action"])
            self.assertEqual(approved_patch, sender.await_args.kwargs["params"])

    async def test_edit_defaults_to_codex_and_allows_an_explicit_dsh_selector(self):
        service = SimpleNamespace(submit=AsyncMock(return_value={"id": "edit", "state": "queued"}))
        for args, engine in ((["edit", "lab", "change a file"], "codex"),
                             (["edit", "dsh", "lab", "change a file"], "dsh")):
            await handle(service, self.runtime, self.message, self.admission, args, pending_actions=self.pending)
            _, _, action, params, _ = service.submit.await_args.args
            self.assertEqual("agent.run", action)
            self.assertEqual({"engine": engine, "mode": "app", "workspace_id": "lab",
                              "goal": "change a file", "edit_workspace": True}, params)

    async def test_short_id_is_resolved_before_actions_within_the_same_scope(self):
        with TemporaryDirectory() as root:
            service = WorkService(Path(root), {"worker_id": "pc", "token_sha256": "0" * 64})

            def create(owner, number):
                ident = f"a123b456-{number:04d}-4000-8000-{number:012d}"
                with patch("fat_fish.work.store.uuid4", side_effect=[ident, uuid4()]):
                    service.store.create(str(number), owner, "pc", "device.status", {}, {})
                return ident

            async def query(command="show"):
                return await handle(service, self.runtime, self.message, self.admission, [command, "A123B456"])

            create(replace(self.owner, conversation="other"), 1)
            self.assertIn("没有匹配", await query())
            ident = create(self.owner, 2)
            for i in range(21):
                service.store.create(f"later{i}", self.owner, "pc", "device.status", {}, {})
            self.assertIn(ident[:8], await query())
            self.assertNotIn(ident, await query())
            with patch.object(service, "control", new=AsyncMock()) as control:
                await query("cancel")
                control.assert_awaited_once_with(self.owner, ident, "task.cancel")
                create(self.owner, 3)
                self.assertIn("a123b4560002", await query("cancel"))
                control.assert_awaited_once()
                await handle(service, self.runtime, self.message, self.admission, ["cancel", "a123b4560002"])
                control.assert_awaited_with(self.owner, ident, "task.cancel")
                self.assertEqual(control.await_count, 2)
            self.assertIn("多个", await query())

    async def test_task_list_and_details_keep_identifiers_and_display_human_readable_types(self):
        with TemporaryDirectory() as root:
            service = WorkService(Path(root), {"worker_id": "pc", "token_sha256": "0" * 64})
            tasks = (
                ("file.get", {}, "发送文件"),
                ("file.put", {"overwrite": True}, "覆盖同名文件"),
                ("effect.play", {"effect": "hearts"}, "播放爱心动画"),
                ("agent.run", {"engine": "dsh", "computer_use": True}, "DeepSeek Harness 操作本机应用"),
                ("agent.run", {"engine": "codex", "edit_workspace": True}, "Codex 准备代码补丁"),
            )
            expected = []
            for action, params, label in tasks:
                row, _ = service.store.create(str(uuid4()), self.owner, "pc", action, params, {})
                service.store.event(row["id"], "pc", 1, "succeeded", {})
                expected.append((row["id"], label))
                if params.get("computer_use"):
                    with self.assertRaises(PermissionError):
                        await service.owned(self.owner, row["id"])
                    with self.assertRaises(PermissionError):
                        await service.owned(replace(self.owner, conversation="other"), row["id"], history_only=True)
                    with self.assertRaises(PermissionError):
                        await service.submit(self.owner, "replay", action, params, SimpleNamespace())
            other = replace(self.owner, conversation="other-owner-chat")
            hidden, _ = service.store.create("other", other, "pc", "device.status", {}, {})
            listing = await handle(service, self.runtime, self.message, self.admission, ["tasks"])
            self.assertNotIn(hidden["id"][:8], listing)
            for task_id, label in expected:
                line = f"电脑任务 {task_id[:8]}：{label}，已完成。"
                self.assertIn(line, listing)
                detail = await handle(service, self.runtime, self.message, self.admission, ["show", task_id])
                self.assertIn(line, detail)

    async def test_overwrite_checks_existing_identity_before_preview_and_uploads_only_after_confirmation(self):
        room = self.message.conversation
        self.runtime.connections = {room.provider: SimpleNamespace(provider=object())}
        with TemporaryDirectory() as root:
            service = WorkService(Path(root), {"worker_id": "pc", "token_sha256": "0" * 64})
            sender = AsyncMock()
            link = Link(SimpleNamespace(close=AsyncMock()), "pc", str(uuid4()),
                        frozenset({"file.stat", "file.put"}), "0" * 64)
            link.send = sender
            service.transport.link = link
            service._upload = AsyncMock()
            data = b"replacement"
            ident = str(uuid4())
            path = service.upload_root / ident
            path.write_bytes(data)
            uploaded = {"artifact_id": ident, "filename": "demo.txt", "size": len(data), "path": str(path),
                        "sha256": hashlib.sha256(data).hexdigest(), "content_type": "application/octet-stream"}
            args = ["overwrite", "lab"]
            with patch("fat_fish.adapters.onebot_files.receive_private_file",
                       new=AsyncMock(return_value=uploaded)):
                await handle(service, self.runtime, self.message, self.admission, args, event=object(),
                             pending_actions=self.pending)
            self.assertEqual("file.stat", sender.await_args.kwargs["action"])
            self.assertEqual({"root": "lab", "path": "demo.txt"}, sender.await_args.kwargs["params"])
            service._upload.assert_not_awaited()
            task_id = sender.await_args.kwargs["task_id"]
            target = {"filename": "demo.txt", "size": 3, "sha256": "a" * 64, "target_identity": "f" * 64}
            service.store.event(task_id, "pc", 1, "succeeded", {"result": target})
            row = service.store.get(task_id)
            await preview_overwrite(service, self.runtime, self.pending, row)
            self.assertIsNone(self.pending.peek(self.actor, self.scope))
            notice = self.runtime.send.await_args.args[2].text
            self.assertTrue(notice.startswith("【系统】"))
            self.verified = True
            await preview_overwrite(service, self.runtime, self.pending, row)
            shown = self.runtime.send.await_args.args[2].text
            self.assertIn("lab\\demo.txt", shown)
            self.assertNotIn("SHA-256", shown)
            self.assertNotIn(target["sha256"], shown)
            self.assertNotIn(uploaded["sha256"], shown)
            operation, pending = self.pending.consume_latest(self.actor, self.scope)
            self.assertEqual("work-overwrite", operation)
            await decide_overwrite(service, self.runtime, self.message, self.admission, pending, approved=False)
            self.assertEqual(1, sender.await_count)
            path.write_bytes(b"tampered")
            reply = await decide_overwrite(service, self.runtime, self.message, self.admission, pending, approved=True)
            self.assertIn("暂存文件已变化", reply)
            self.assertEqual(1, sender.await_count)
            path.write_bytes(data)
            await decide_overwrite(service, self.runtime, self.message, self.admission, pending, approved=True)
            self.assertEqual("file.put", sender.await_args.kwargs["action"])
            params = sender.await_args.kwargs["params"]
            self.assertEqual({"root": "lab", "filename": "demo.txt", "artifact_id": params["artifact_id"],
                              "overwrite": True, "expected_sha256": target["sha256"],
                              "target_identity": target["target_identity"]}, params)
            self.assertNotEqual(ident, params["artifact_id"])
            self.assertEqual(data, (service.upload_root / params["artifact_id"]).read_bytes())
            await service.close()


class WorkFileTurnTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def native():
        return SimpleNamespace(get_messages=lambda: (), set_extra=lambda key, value: None, stop_event=lambda: None)

    async def test_link_only_supersedes_a_matching_unsubmitted_standalone_file(self):
        turns = ChatTurns()
        message = incoming()
        t = asyncio.get_running_loop().time()
        original = turns.receive(message, self.native(), t, work_file="sample.txt")
        before = turns.admit(original, "owner")
        provider, bot, peer = message.conversation.provider, message.conversation.bot, message.sender.subject
        unrelated = turns.hold_work_file(provider, bot, peer, "a different message", t + 1)
        self.assertTrue(before.commit())
        self.assertFalse(turns.link_work_file(unrelated, message, message.message_id, "owner"))
        turns.resolve_work_file(unrelated)
        late = turns.hold_work_file(provider, bot, peer, message.message_id, t + 1)
        self.assertFalse(turns.link_work_file(late, message, message.message_id, "owner"))
        self.assertFalse(before.superseded)
        turns.resolve_work_file(late)
        turns.finish(before)

        next_input = turns.receive(message, self.native(), t, work_file="sample.txt")
        waiting = turns.admit(next_input, "owner")
        exact = turns.hold_work_file(provider, bot, peer, message.message_id, t + 1)
        self.assertFalse(waiting.commit())
        self.assertFalse(turns.link_work_file(exact, message, message.message_id, "other-owner"))
        self.assertTrue(turns.link_work_file(exact, message, message.message_id, "owner"))
        turns.resolve_work_file(exact)
        with self.assertRaises(Superseded):
            waiting.commit()
        turns.finish(waiting)

    async def test_invalid_link_releases_submission_and_pending_file_can_be_flagged(self):
        turns = ChatTurns()
        message = incoming()
        t = asyncio.get_running_loop().time()
        original = turns.receive(message, self.native(), t, work_file="sample.txt")
        waiting = turns.admit(original, "owner")
        provider, bot, peer = message.conversation.provider, message.conversation.bot, message.sender.subject
        tentative = turns.hold_work_file(provider, bot, peer, None, t + 1)
        self.assertFalse(waiting.commit())
        turns.resolve_work_file(tentative)
        self.assertTrue(waiting.commit())
        self.assertFalse(waiting.superseded)
        turns.finish(waiting)

        pending = turns.receive(message, self.native(), t, work_file="sample.txt")
        valid = turns.hold_work_file(provider, bot, peer, None, t + 1)
        self.assertTrue(turns.link_work_file(valid, message, message.message_id, "owner"))
        self.assertTrue(pending.work_linked)
        turns.resolve_work_file(valid)
        turns.resolve(pending)

    async def test_a_turn_with_other_user_text_is_never_suppressed(self):
        turns = ChatTurns()
        message = incoming()
        t = asyncio.get_running_loop().time()
        original = turns.receive(message, self.native(), t, work_file="sample.txt")
        previous = turns.admit(original, "owner")
        previous.task = SimpleNamespace(cancel=lambda: None)
        follow_up = replace(message, message_id="other-input", text="Keep this in the conversation")
        current = turns.admit(turns.receive(follow_up, self.native(), t + 0.1), "owner")
        self.assertTrue(previous.superseded)
        hold = turns.hold_work_file(message.conversation.provider, message.conversation.bot,
                                    message.sender.subject, message.message_id, t + 0.2)
        self.assertFalse(turns.link_work_file(hold, message, message.message_id, "owner"))
        self.assertTrue(current.commit())
        turns.resolve_work_file(hold)
        turns.finish(current)


class NativeFileAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_native_onebot_http_endpoint_is_strict_and_does_not_weaken_general_https(self):
        native = "http://8.8.8.8:8080/ftn_handler/token?auth=x%2Bz&isthumb=0"
        self.assertEqual(native, str(native_private_file_endpoint({"url": native})))
        with self.assertRaises(NotSubmitted):
            qq_https(native)
        for url in (native.replace("8.8.8.8", "127.0.0.1"), native.replace("8.8.8.8", "224.0.0.1"),
                    native.replace("8.8.8.8", "untrusted.invalid"), native.replace(":8080", ":9999"),
                    native.replace(":8080", ""),
                    native.replace("/ftn_handler", "/%2e%2e"), native.replace("isthumb=0", "isthumb=1"),
                    native.replace("auth=", "isthumb=0&auth="), native.replace("8.8.8.8", "user@8.8.8.8")):
            with self.subTest(url=url), self.assertRaises(NotSubmitted):
                native_private_file_endpoint({"url": url})

    def qq_file_event(self, message_id, parts, *, peer="456", instance="fixture", reply_to=None,
                      quoted_sender=None, received_at=1000, ingress=None, kind=ChatKind.PRIVATE):
        address = ProviderId("qq", instance)
        message = MessageEvent(Conversation(address, "123", kind, peer, peer), Account(address, peer),
                               str(message_id), received_at, "/work save lab", reply_to=reply_to,
                               quoted_sender=quoted_sender)
        raw = {"post_type": "message", "message_type": kind.value, "message_id": message_id,
               "user_id": int(peer), "self_id": 123, "time": received_at, "message": parts}
        return SimpleNamespace(message_obj=SimpleNamespace(raw_message=raw),
                               get_extra=lambda key: ingress if key == "_ffa_ingress_monotonic" else None), message

    def test_recent_excludes_attachments_arriving_after_the_command(self):
        cache = PrivateFiles(clock=lambda: 1000)
        first = {"type": "file", "data": {"file_id": "earlier", "name": "earlier.txt"}}
        second = {"type": "file", "data": {"file_id": "later", "name": "later.txt"}}
        cache.capture(*self.qq_file_event(18, [second], ingress=2.25))
        request = self.qq_file_event(20, [], ingress=2.0)
        with self.assertRaises(NotSubmitted):
            cache.select(*request, recent=True, recalled=lambda _: False)
        cache.capture(*self.qq_file_event(17, [first], ingress=1.75))
        self.assertEqual("17", cache.select(*request, recent=True, recalled=lambda _: False).message_id)

    def test_quote_is_bound_to_verified_fresh_original_file_in_exact_private_session(self):
        now = [1000]
        cache = PrivateFiles(clock=lambda: now[0])
        file = {"type": "file", "data": {"file_id": "trusted-id", "name": "sample.txt"}}
        quote = {"type": "reply", "data": {"id": -17}}
        original = self.qq_file_event(-17, [file])
        cache.capture(*original)
        self.assertEqual("sample.txt", standalone_private_file(*original))
        captioned = self.qq_file_event(-18, [file, {"type": "text", "data": {"text": "Keep this context"}}])
        self.assertIsNone(standalone_private_file(*captioned))
        command = {"type": "text", "data": {"text": "/work save lab"}}
        raw_quote, _ = self.qq_file_event(20, [quote, command], reply_to="-17", quoted_sender="456")
        self.assertEqual(("save", "lab", False, "-17"), native_work_file_command(raw_quote.message_obj.raw_message))
        good = self.qq_file_event(20, [quote], reply_to="-17", quoted_sender="456")
        item = cache.select(*good, recalled=lambda _: False)
        self.assertEqual(("trusted-id", "", "sample.txt"), item.metadata)
        foreign = self.qq_file_event(21, [quote], peer="789", reply_to="-17")
        other_instance = self.qq_file_event(22, [quote], instance="unrelated", reply_to="-17")
        forged = self.qq_file_event(23, [quote], reply_to="-17", quoted_sender="789")
        group = self.qq_file_event(24, [quote], kind=ChatKind.GROUP, reply_to="-17")
        for pair in (foreign, other_instance, forged, group):
            with self.subTest(event=pair), self.assertRaises(NotSubmitted):
                cache.select(*pair, recalled=lambda _: False)
        with self.assertRaises(NotSubmitted):
            cache.select(*good, recalled=lambda item_id: item_id == "-17")
        now[0] = 1301
        with self.assertRaises(NotSubmitted):
            cache.select(*good, recalled=lambda _: False)

    async def test_recent_requires_unique_file_and_download_uses_native_id_not_file_url(self):
        cache = PrivateFiles(clock=lambda: 1000)
        file = {"type": "file", "data": {"file_id": "native-id", "file_hash": "native-hash",
                                         "name": "sample.txt", "url": "https://attacker.invalid/fake"}}
        bogus = self.qq_file_event(15, [file], received_at=800)
        bogus[0].message_obj.raw_message["self_id"] = 999
        cache.capture(*bogus)
        recent = self.qq_file_event(20, [])
        with self.assertRaises(NotSubmitted):
            cache.select(*recent, recent=True, recalled=lambda _: False)
        cache.capture(*self.qq_file_event(17, [file]))
        action = AsyncMock(return_value={"url": "https://attacker.invalid/fake"})
        provider = SimpleNamespace(private_files=cache, retractions=None, context=SimpleNamespace(
            platform_instance=lambda: SimpleNamespace(get_client=lambda: SimpleNamespace(call_action=action)),
        ))
        with TemporaryDirectory() as root, self.assertRaises(NotSubmitted):
            await receive_private_file(provider, *recent, Path(root), lambda: True, recent=True)
        action.assert_awaited_once_with("get_private_file_url", user_id=456, file_id="native-id",
                                        file_hash="native-hash")
        cache.capture(*self.qq_file_event(18, [file]))
        with self.assertRaises(NotSubmitted):
            cache.select(*recent, recent=True, recalled=lambda _: False)
        self.assertEqual("17", cache.select(*recent, recent=True, recalled=lambda ident: ident == "18").message_id)

    async def test_uses_native_file_id_not_embedded_url(self):
        event = SimpleNamespace(message_obj=SimpleNamespace(raw_message={
            "message": [{"type": "file", "data": {
                "file_id": "native-token", "file_name": "report.txt", "url": "http://127.0.0.1/data"
            }}],
        }))
        self.assertEqual(("native-token", "", "report.txt"), private_attachment(event, incoming()))
        with self.assertRaises(NotSubmitted):
            private_attachment(event, incoming(ChatKind.GROUP))

    async def test_upload_uses_checked_private_route_and_reports_uncertain_response(self):
        action = AsyncMock(return_value={"message_id": -17})
        native = SimpleNamespace(get_client=lambda: SimpleNamespace(call_action=action))
        provider = SimpleNamespace(context=SimpleNamespace(platform_instance=lambda: native),
                                   outbound_origin=lambda _: "observed", healthy=AsyncMock(return_value=True))
        address = ProviderId("qq", "test")
        room = Conversation(address, "123", ChatKind.PRIVATE, "456", "test")
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "staged"
            path.write_text("sample", encoding="utf-8")
            message = Outgoing("", (Media("file", str(path), "text/plain", "sample.txt"),))
            with self.assertRaises(NotSubmitted):
                await upload_private_file(provider, room, message, lambda: False)
            action.assert_not_awaited()
            self.assertEqual(await upload_private_file(provider, room, message, lambda: True),
                             NativeReplyReceipt("-17", True))
            action.assert_awaited_once_with("send_private_msg", user_id=456, message=[
                {"type": "file", "data": {"file": path.as_uri(), "name": "sample.txt"}}])
            action.return_value = {"file_id": "native-file"}
            with self.assertRaises(ConnectionError):
                await upload_private_file(provider, room, message, lambda: True)
