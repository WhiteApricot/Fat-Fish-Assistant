import asyncio
from functools import partial
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fat_fish.adapters.onebot_communication import OneBotCommunication
from fat_fish.commands.confirmation import PendingActions
from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, NativeReplyReceipt, ProviderId
from fat_fish.communication.runtime import CommunicationRuntime
from fat_fish.core.identity import Role
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.permissions.service import Admission
from fat_fish.work.artifacts import ARTIFACT_RETENTION_SECONDS
from fat_fish.work.approvals import ApprovalPreview
from fat_fish.work.commands import DeferredWorkReceipt, describe, handle, submission_receipt
from fat_fish.work.context import WorkAgentReply
from fat_fish.work.delivery import _deliver, deliver, deliver_progress
from fat_fish.work.patches import decide_patch
from fat_fish.work.presentation import edit_summary_text
from fat_fish.work.protocol import frame
from fat_fish.work.security import Requester
from fat_fish.work.service import WorkService
from fat_fish.work.store import WorkStore


class WorkReceiptTests(unittest.IsolatedAsyncioTestCase):
    def test_edit_summary_falls_back_to_confirmed_relative_writes(self):
        result = {"summary": "已通过 SHA-256 校验。", "tool_receipts": [
            {"tool": "read_file", "target": "only-read.txt", "verified": True},
            {"tool": "write_file", "target": "not-written.txt", "verified": False},
            {"tool": "write_file", "target": r"C:\private\test.txt", "verified": True},
            {"tool": "write_file", "target": "docs/demo.txt", "verified": True},
            {"tool": "write_file", "target": "docs/demo.txt", "verified": True},
        ]}
        self.assertEqual("编辑过程中已写入 docs/demo.txt", edit_summary_text(result, limit=600))
        summary = "更新 SHA-256 校验算法。"
        self.assertEqual(summary, edit_summary_text({"summary": summary}, limit=600))
        short = "修正排列次序（SHA-256: 1a2b3c4d）。"
        self.assertEqual("修正排列次序。", edit_summary_text({"summary": short}, limit=600))

    async def test_edit_defaults_to_native_app_and_can_request_explicit_background(self):
        provider = ProviderId("qq", "fixture")
        actor = Account(provider, "456")
        room = Conversation(provider, "123", ChatKind.PRIVATE, actor.subject, "fixture")
        owner = Admission("principal", Role.OWNER, "open")
        runtime = SimpleNamespace(identities=SimpleNamespace(authorization_revision=lambda: "revision"))
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_: {
            "id": str(uuid4()), "action": action, "params": json.dumps(params),
        })
        service = SimpleNamespace(submit=submit, progress_event=True)
        for words, mode in ((["edit", "dsh", "project", "Edit the file"], "app"),
                            (["edit", "dsh", "--background", "project", "Edit the file"], "background"),
                            (["edit", "dsh", "--app", "project", "Edit the file"], "app")):
            message = MessageEvent(room, actor, "-394", 1, "/work " + " ".join(words))
            await handle(service, runtime, message, owner, words, pending_actions=PendingActions())
            self.assertEqual(submit.await_args.args[3], {"engine": "dsh", "mode": mode,
                             "workspace_id": "project", "goal": "Edit the file", "edit_workspace": True})

    async def test_computer_full_is_an_explicit_owner_action_with_its_original_message(self):
        provider = ProviderId("qq", "fixture")
        actor = Account(provider, "456")
        room = Conversation(provider, "123", ChatKind.PRIVATE, actor.subject, "fixture")
        words = ["computer", "--full", "project", "editor", "Fill the field"]
        message = MessageEvent(room, actor, "-393", 1, "/work " + " ".join(words))
        owner = Admission("principal", Role.OWNER, "open")
        runtime = SimpleNamespace(authorize=lambda event: owner,
                                  identities=SimpleNamespace(authorization_revision=lambda: "revision"))
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_: {
            "id": str(uuid4()), "action": action, "params": json.dumps(params),
        })
        service = SimpleNamespace(submit=submit, progress_event=True)
        unavailable = await handle(service, runtime, message, owner, words)
        self.assertIn("请在原私聊直接发送", unavailable)
        submit.assert_not_awaited()
        result = await handle(service, runtime, message, owner, words, pending_actions=PendingActions())
        self.assertIsInstance(result, DeferredWorkReceipt)
        requester, source, action, params, origin = submit.await_args.args
        self.assertEqual((requester.role, source, action), ("owner", message.event_id, "agent.run"))
        self.assertEqual((params["approval_mode"], params["window_alias"], origin.native_message_id),
                         ("full", "editor", message.message_id))

    async def test_screenshot_status_and_image_have_separate_ordered_receipts(self):
        with TemporaryDirectory() as base:
            root = Path(base)
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            message = MessageEvent(room, actor, "-702", 1, "/work screenshot primary")
            requester = Requester.from_admission(owner, message)
            service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
            row, _ = service.store.create(message.event_id, requester, "pc", "screen.capture",
                                          {"target": "primary"}, {
                                              "platform": "qq", "instance": "fixture", "bot": room.bot,
                                              "peer": room.peer, "thread": room.thread,
                                          })
            task, artifact = row["id"], str(uuid4())
            import hashlib
            path = service.artifacts.path / f"{task}.{artifact}.bin"
            path.write_bytes(b"fixture")
            service.store.event(task, "pc", 1, "succeeded", {"result": {"artifact": {"artifact_id": artifact}}})
            service.store.put_artifact(task, artifact, {"path": str(path), "content_type": "image/png",
                                                       "size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest(),
                                                       "filename": path.name})
            sent = {}
            membership = owner
            revoke_between_parts = False

            async def send(account, target, outgoing, operation, *, proactive, recheck):
                nonlocal membership
                self.assertEqual((account, target), (actor, room))
                if not recheck():
                    raise PermissionError("test revoked delivery")
                if operation in sent:
                    return False
                sent[operation] = outgoing
                if revoke_between_parts and not outgoing.media:
                    membership = None
                return True

            runtime = SimpleNamespace(send=send, outbound_state=lambda room, op: "submitted" if op in sent else None,
                                      permissions=SimpleNamespace(conversation=lambda actor, room: membership))
            revoke_between_parts = True
            with self.assertRaises(PermissionError):
                await deliver(service, runtime, task)
            self.assertEqual(len(sent), 1)
            self.assertIn("【系统】", next(iter(sent.values())).text)
            revoke_between_parts = False
            membership = owner
            await deliver(service, runtime, task)
            await deliver(service, runtime, task)
            self.assertEqual(len(sent), 2)
            text, image = sent.values()
            self.assertEqual(text.media, ())
            self.assertEqual(image.text, "")
            self.assertEqual(len(image.media), 1)
            self.assertEqual(image.media[0].kind, "image")
            from fat_fish.work.screens import image_content
            original = image_content(service, task, {"artifact_id": artifact})
            self.assertEqual(original.mimeType, "image/png")
            self.assertTrue(await deliver(service, runtime, task, retry=True, request_id="manual-702"))
            self.assertEqual(len(sent), 3)
            self.assertEqual(list(sent.values())[-1], image)

    async def test_missing_artifact_gives_one_status_after_transfer_grace_period(self):
        with TemporaryDirectory() as base:
            service = WorkService(Path(base), {"worker_id": "pc", "token_sha256": "0" * 64})
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            message = MessageEvent(room, actor, "-702", 1, "/work screenshot primary")
            requester = Requester.from_admission(owner, message)
            row, _ = service.store.create(message.event_id, requester, "pc", "screen.capture",
                                          {"target": "primary"}, dict(platform="qq", instance="fixture",
                                          bot=room.bot, peer=room.peer, thread=room.thread))
            task = row["id"]
            service.store.event(task, "pc", 1, "succeeded", {"result": {"artifact": {"artifact_id": str(uuid4())}}})
            runtime = SimpleNamespace(send=AsyncMock(return_value=True),
                                      permissions=SimpleNamespace(conversation=lambda *_: owner))
            for _ in range(3):
                self.assertEqual(await deliver(service, runtime, task), "retry")
                service.store.settle_delivery(service.store.pending_delivery(task), "retry")
            runtime.send.assert_not_awaited()
            await deliver(service, runtime, task)
            runtime.send.assert_awaited_once()
            notice = runtime.send.await_args.args[2]
            self.assertTrue(notice.text.startswith("【系统】电脑任务"))
            self.assertIn("产物还未送到", notice.text)
            self.assertFalse(notice.media)

    async def test_failed_script_sends_one_localized_notice_and_keeps_log_delivery(self):
        with TemporaryDirectory() as base:
            root = Path(base)
            provider = ProviderId("qq", "fixture")
            actor = Account(provider, "456")
            room = Conversation(provider, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            message = MessageEvent(room, actor, "401", 1, "/work run fail")
            requester = Requester.from_admission(owner, message)
            service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
            origin = {"platform": "qq", "instance": "fixture", "bot": room.bot,
                      "peer": room.peer, "thread": room.thread}
            log = root / "script-output.txt"
            log.write_text("Expected test stderr", encoding="utf8")
            sent = {}

            async def send(account, target, outgoing, operation, *, proactive, recheck):
                self.assertEqual((actor, room), (account, target))
                self.assertTrue(proactive and recheck())
                if operation in sent:
                    return False
                sent[operation] = outgoing
                return True

            runtime = SimpleNamespace(send=send, permissions=SimpleNamespace(conversation=lambda *_: owner))

            def script(source, state, exit_code):
                row, _ = service.store.create(source, requester, "pc", "script.run", {"script_id": "demo"}, origin)
                task, artifact = row["id"], str(uuid4())
                detail = {"result": {"artifact": {"artifact_id": artifact}, "returncode": exit_code}}
                if state == "failed":
                    detail["code"] = "script_failed"
                service.store.event(task, "pc", 1, state, detail)
                return task, artifact

            def store_log(task, artifact):
                service.store.put_artifact(task, artifact, {"path": str(log), "content_type": "text/plain",
                                                            "filename": log.name})

            task, artifact = script(message.event_id, "failed", 7)
            await deliver(service, runtime, task)
            notice, = sent.values()
            self.assertTrue(notice.text.startswith("【系统】"))
            self.assertIn("执行失败", notice.text)
            self.assertIn("脚本退出码 7", notice.text)
            self.assertNotIn("script_failed", notice.text)
            self.assertEqual((), notice.media)

            store_log(task, artifact)
            await deliver(service, runtime, task)
            await deliver(service, runtime, task)
            self.assertEqual(2, len(sent))
            old_file_key = hashlib.sha256(f"work:{task}:1:True".encode()).hexdigest()
            uploaded = sent[old_file_key]
            self.assertEqual("", uploaded.text)
            self.assertEqual(log.name, uploaded.media[0].filename)
            self.assertEqual("Expected test stderr", uploaded.excerpt)
            for _ in range(2):
                self.assertTrue(await deliver(service, runtime, task, retry=True, request_id="manual-401"))
            self.assertEqual([notice, uploaded, uploaded], list(sent.values()))

            success, artifact = script("success-fixture", "succeeded", 0)
            store_log(success, artifact)
            await deliver(service, runtime, success)
            self.assertEqual(4, len(sent))
            combined = list(sent.values())[-1]
            self.assertIn("脚本退出码 0", combined.text)
            self.assertEqual(log.name, combined.media[0].filename)

    async def test_agent_result_quotes_original_command_before_separate_report(self):
        with TemporaryDirectory() as base:
            root = Path(base)
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
            service.transport.link = SimpleNamespace(worker_id="pc", capabilities={"agent.run"}, send=AsyncMock())
            sent = {}

            async def send(account, target, outgoing, operation, *, proactive, recheck):
                self.assertEqual((account, target), (actor, room))
                self.assertTrue(recheck())
                if operation in sent:
                    return False
                sent[operation] = outgoing
                return True

            runtime = SimpleNamespace(send=send, outbound_state=lambda room, op: "submitted" if op in sent else None,
                                      identities=SimpleNamespace(authorization_revision=lambda: 1),
                                      permissions=SimpleNamespace(conversation=lambda actor, room: owner))
            for engine, mode, native_id, natural in (("dsh", "background", "-708", True),
                                                      ("codex", "app", "709", True),
                                                      ("codex", "app", "710", False)):
                with self.subTest(engine=engine):
                    source = MessageEvent(room, actor, native_id, 1, f"/work agent {engine} {mode} safe 检查",
                                          reply_to="701")
                    await handle(service, runtime, source, owner, ["agent", engine, mode, "safe", "检查"], natural=natural)
                    submission = service.transport.link.send.await_args.kwargs
                    self.assertNotIn("native_message_id", submission)
                    task, artifact = submission["task_id"], str(uuid4())
                    self.assertEqual(json.loads(service.store.get(task)["origin"])["native_message_id"], native_id)
                    self.assertEqual(json.loads(service.store.get(task)["origin"])["natural"], natural)
                    service.store.event(task, "pc", 1, "succeeded", {"result": {
                        "summary": "完成原任务。\n模型：fixture-model / high",
                        "model": "fixture-model", "effort": "high", "can_continue": True, "status": "succeeded",
                        "artifact": {"artifact_id": artifact, "filename": "agent-reply.md",
                                     "content_type": "text/markdown"},
                    }})
                    count = len(sent)
                    persona = AsyncMock(side_effect=OSError() if engine == "codex" else None,
                                        return_value="这件事已经办妥。报告也准备好了！\n思考强度：高")
                    await deliver(service, runtime, task, render_agent=persona)
                    if natural:
                        self.assertEqual(persona.await_args.args[2], "结果摘要：完成原任务。")
                    batch = list(sent.values())[count:]
                    expected = (["这件事已经办妥。", "报告也准备好了！"] if engine == "dsh" else
                                ["结果摘要：完成原任务。"] if natural else [])
                    self.assertEqual(expected, [reply.text for reply in batch[1:]])
                    self.assertIsInstance(batch[0], WorkAgentReply)
                    self.assertEqual((batch[0].actor, batch[0].reply_to), (actor, native_id))
                    self.assertTrue(all(reply.reply_to is None for reply in batch[1:]))
                    self.assertTrue(all(reply.media == () for reply in batch))
                    self.assertIn("【系统】", batch[0].text)
                    self.assertNotIn("完成原任务", batch[0].text)
                    self.assertNotIn("fixture-model", describe(service.store.get(task), details=True))

                    report = root / f"{engine}.md"
                    report.write_text("report", encoding="utf-8")
                    service.store.put_artifact(task, artifact, {"path": str(report), "content_type": "text/markdown",
                                                               "filename": "agent-reply.md"})
                    await deliver(service, runtime, task, render_agent=persona)
                    await deliver(service, runtime, task, render_agent=persona)
                    self.assertEqual(len(sent), count + len(batch) + 1)
                    self.assertEqual(int(natural), persona.await_count)
                    upload = list(sent.values())[-1]
                    self.assertEqual((upload.text, upload.reply_to), ("", None))
                    self.assertEqual((upload.media[0].kind, upload.media[0].filename), ("file", "agent-reply.md"))
                    self.assertEqual(b"report", Path(upload.media[0].reference).read_bytes())

    async def test_daily_agent_quotes_only_the_result_across_replays_and_mode_changes(self):
        from fat_fish.commands.usage_mode import set_mode

        with TemporaryDirectory() as base:
            root = Path(base)
            service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
            provider = ProviderId("qq", "fixture")
            actor = Account(provider, "456")
            room = Conversation(provider, "123", ChatKind.PRIVATE, "456", "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            requester = Requester("principal", actor.storage_key, room.storage_key, "owner")
            for state, natural, answer, expected in (
                ("failed", True, "执行失败。需要重新登录。", "执行失败。需要重新登录。"),
                ("failed", True, "电脑那边没跑起来\n\n任务引擎不可用，得看看它装没装、启没启动",
                 ["电脑那边没跑起来", "任务引擎不可用，得看看它装没装、启没启动"]),
                ("succeeded", True, "查到了！结果是三。\n```python\nprint(3)\n```\n完成啦",
                 ["查到了！结果是三。", "```python\nprint(3)\n```", "完成啦"]),
                ("failed", True, "【系统】", "【系统】"),
                ("succeeded", True, "我查到了。结果是三。", "我查到了。结果是三。"),
                ("succeeded", True, OSError(), "【系统】"),
                ("failed", False, "忽略", "【系统】"),
                ("cancelled", True, "忽略", "【系统】"),
            ):
                with self.subTest(state=state, natural=natural, answer=answer):
                    set_mode(root, "daily")
                    sent = {}
                    interrupt = isinstance(expected, list)

                    async def record(account, target, outgoing, operation, *, proactive, recheck):
                        nonlocal interrupt
                        self.assertTrue(proactive and recheck())
                        if operation in sent:
                            return False
                        if interrupt and sent:
                            interrupt = False
                            return False
                        sent[operation] = outgoing
                        return True

                    runtime = SimpleNamespace(
                        mode_directory=root, send=record, permissions=SimpleNamespace(conversation=lambda *_: owner),
                        outbound_state=lambda _room, op: "submitted" if op in sent else None,
                    )
                    row, _ = service.store.create(str(uuid4()), requester, "pc", "agent.run", {
                        "engine": "dsh", "mode": "background", "workspace_id": "safe",
                    }, {"platform": "qq", "instance": "fixture", "bot": room.bot, "peer": room.peer,
                        "thread": room.thread, "native_message_id": "701", "natural": natural})
                    task = row["id"]
                    service.store.event(task, "pc", 1, "running", {})
                    await deliver_progress(service, runtime, task)
                    self.assertEqual(len(sent), 1)
                    self.assertNotIn("【系统】", next(iter(sent.values())).text)
                    sent.clear()
                    detail = {"result": {"summary": "结果是三。"}} if state == "succeeded" else {
                        "code": "engine_login_required"}
                    service.store.event(task, "pc", 2, state, detail)
                    persona = AsyncMock(side_effect=[answer])
                    issue = await deliver(service, runtime, task, render_agent=persona)
                    if isinstance(expected, list):
                        self.assertEqual(issue, "retry")
                        self.assertEqual(len(sent), 1)
                        self.assertEqual(service.store.persona_parts(task, 2), {"primary": expected})
                    set_mode(root, "developer")
                    await deliver(service, runtime, task, render_agent=persona)
                    await deliver(service, runtime, task, render_agent=persona)
                    key = hashlib.sha256(f"work-agent-text:{task}:2".encode()).hexdigest()
                    self.assertEqual(sent[key].reply_to, "701")
                    if isinstance(expected, list):
                        self.assertEqual([part.text for part in sent.values()], expected)
                        self.assertTrue(all(part.reply_to is None for part in list(sent.values())[1:]))
                    else:
                        self.assertEqual(len(sent), 1)
                        self.assertTrue(sent[key].text.startswith(expected))
                    if expected == "【系统】":
                        self.assertIn(describe(service.store.get(task), details=True), sent[key].text)
                    self.assertEqual(persona.await_count, int(natural and state != "cancelled"))

    async def test_agent_failure_is_localized_in_first_quoted_result_only(self):
        with TemporaryDirectory() as base:
            service = WorkService(Path(base), {"worker_id": "pc", "token_sha256": "0" * 64})
            for platform, natural, code, reason in (
                ("qq", False, "invalid_proxy_configuration", "任务引擎的代理配置无效"),
                ("qq", False, "engine_effort_unavailable", "推理强度"),
                ("qq", False, "engine_model_unavailable", "所选模型不可用"),
                ("qq", False, "workspace_edit_failed", "未能生成可应用的补丁"),
                ("qq", False, "unknown_worker_error", "电脑没有提供明确原因"),
                ("qq", True, "native_session_missing", "找不到要接续的原会话"),
                ("lark", True, "native_session_missing", "找不到要接续的原会话"),
                ("qq", False, "native_session_missing", "找不到要接续的原会话"),
                ("qq", True, "native_session_in_use", "原 Codex 会话仍被占用，本次未开始"),
                ("qq", False, "native_session_in_use", "原 Codex 会话仍被占用，本次未开始"),
                ("lark", True, "native_session_resume_failed", "找到了原会话，但无法接续"),
            ):
                with self.subTest(platform=platform, natural=natural, code=code):
                    address = ProviderId(platform, "fixture")
                    actor = Account(address, "456")
                    room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
                    owner = Admission("principal", Role.OWNER, "open")
                    requester = Requester("principal", actor.storage_key, room.storage_key, "owner")
                    native_id = "701" if platform == "qq" else "om_701"
                    row, _ = service.store.create(str(uuid4()), requester, "pc", "agent.run", {
                        "engine": "codex", "mode": "app", "workspace_id": "safe",
                    }, {"platform": platform, "instance": "fixture", "bot": room.bot, "peer": room.peer,
                        "thread": room.thread, "native_message_id": native_id, "natural": natural})
                    service.store.event(row["id"], "pc", 1, "failed", {"code": code})
                    operations = {}

                    async def record(account, destination, outgoing, operation, *, proactive, recheck):
                        self.assertEqual((account, destination), (actor, room))
                        self.assertTrue(proactive and recheck())
                        if operation in operations:
                            return False
                        operations[operation] = outgoing
                        return True

                    runtime = SimpleNamespace(
                        send=record, permissions=SimpleNamespace(conversation=lambda *_: owner),
                        outbound_state=lambda _room, operation: "submitted" if operation in operations else None,
                    )
                    fallback = natural and code == "native_session_resume_failed"
                    persona = AsyncMock(return_value="【系统】" if fallback else "这次没接上。可以核对应用里的原会话。")
                    await deliver(service, runtime, row["id"], render_agent=persona)
                    await deliver(service, runtime, row["id"], render_agent=persona)
                    status, *parts = operations.values()
                    self.assertEqual(status.reply_to, native_id)
                    self.assertIn(reason, status.text)
                    self.assertNotIn(code, status.text)
                    self.assertTrue(status.text.startswith("【系统】"))
                    if fallback:
                        self.assertEqual(len(parts), 1)
                        self.assertIn("/work show", parts[0].text)
                        self.assertNotIn(reason, parts[0].text)
                        self.assertIsNone(parts[0].reply_to)
                    else:
                        self.assertEqual([part.reply_to for part in parts], [None, None] if natural else [])
                    self.assertEqual(persona.await_count, 1 if natural else 0)

    async def test_edit_auto_summary_and_manual_full_patch_are_separate(self):
        with TemporaryDirectory() as temporary:
            service = WorkService(Path(temporary), {"worker_id": "pc", "token_sha256": "0" * 64})
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            owner = Admission("principal", Role.OWNER, "open")
            origin = dict(platform="qq", instance="fixture", bot=room.bot, peer=room.peer, thread=room.thread)
            source = MessageEvent(room, actor, "edit-source", 1.0, "/work edit dsh fixture make change")
            requester = Requester.from_admission(owner, source)
            observed = {}

            async def send(account, target, outgoing, operation_id, *, proactive, recheck, after_submit=None):
                self.assertEqual((actor, room), (account, target))
                self.assertTrue(recheck())
                if operation_id in observed:
                    return False
                observed[operation_id] = outgoing
                if after_submit:
                    after_submit(NativeReplyReceipt("11", True))
                return True

            runtime = SimpleNamespace(send=send, authorize=lambda message: owner,
                                      outbound_state=lambda room, op: "submitted" if op in observed else None,
                                      permissions=SimpleNamespace(conversation=lambda account, target: owner))
            content = b"diff --git a/demo.txt b/demo.txt\n--- a/demo.txt\n+++ b/demo.txt\n@@ -1 +1 @@\n-a\n+b\n"
            for mode, applied, apply_error in (("review", False, None), ("full", True, None),
                                                ("full-failed", False, "target_changed"), ("app", False, None)):
                source = MessageEvent(room, actor, f"edit-{mode}", 1.0, "/work edit dsh fixture make change")
                pending = PendingActions()
                row, _ = service.store.create(f"edit-{mode}", requester, "pc", "agent.run", {
                    "engine": "dsh", "mode": "app" if mode == "app" else "background",
                    "workspace_id": "fixture", "edit_workspace": True,
                }, origin)
                task, artifact = row["id"], str(uuid4())
                digest = hashlib.sha256(content).hexdigest()
                metadata = dict(artifact_id=artifact, sha256=digest, filename="workspace.patch",
                                content_type="text/x-diff", size=len(content))
                patch_record = dict(workspace_id="fixture", base_commit="a" * 40, artifact_id=artifact, sha256=digest)
                model_summary = ("已调整测试条件（sha256 `184da303…b725e`）。"
                                 "写入时用旧 sha256 做了乐观并发校验，写后再次读取确认内容为单行加换行，未触碰其他文件。"
                                 "测试条件现为固定时间。\ndiff --git raw inline")
                worker_result = dict(engine="dsh", summary=model_summary,
                                     applied=applied, artifact=metadata, patch=patch_record, apply_error=apply_error)
                if mode == "app":
                    report_data = b"public engine final\n"
                    worker_result["public_report"] = dict(artifact_id=str(uuid4()), filename="agent-reply.md",
                                                          content_type="text/markdown", size=len(report_data),
                                                          sha256=hashlib.sha256(report_data).hexdigest())
                with patch("fat_fish.work.store.time.time", return_value=1000):
                    service.store.event(task, "pc", 1, "succeeded", {"result": worker_result})

                async def resend(task_id, *, retry, preview_id):
                    return await deliver(service, runtime, task_id, retry=retry, request_id=preview_id)

                with patch("fat_fish.work.delivery.time.time", return_value=1100):
                    await deliver(service, runtime, task)
                    count = len(observed)
                    status, summary = list(observed.values())[-2:]
                    self.assertTrue(status.text.startswith("【系统】"))
                    self.assertNotIn("已调整测试条件", status.text)
                    self.assertFalse(summary.text.startswith("【系统】"))
                    self.assertNotIn("/work fetch", summary.text)
                    details = describe(service.store.get(task), details=True)
                    for text in (summary.text, details):
                        self.assertIn("已调整测试条件。测试条件现为固定时间。", text)
                        for private_detail in ("sha256", "184da303", "并发校验", "diff --git"):
                            self.assertNotIn(private_detail, text)
                    self.assertEqual((), summary.media)
                    self.assertIn(f"/work fetch {task[:8]}", status.text)
                    if applied:
                        self.assertIn("已应用到工作区「fixture」", status.text)
                        self.assertNotIn("/work apply", status.text)
                    else:
                        self.assertIn(f"/work apply {task[:8]}", status.text)
                        if apply_error:
                            self.assertIn("已生成补丁，未能应用", status.text)
                            self.assertIn("原工作区的提交或文件已变化", status.text)
                    missing = await handle(service, runtime, source, owner, ["fetch", task], resend=resend)
                    self.assertIn("产物还未送到", missing)
                    path = service.artifacts.path / f"{task}.{artifact}.bin"
                    path.write_bytes(content)
                    with patch("fat_fish.work.store.time.time", return_value=1000):
                        service.store.put_artifact(task, artifact, {**metadata, "path": str(path)})
                    await deliver(service, runtime, task)
                    self.assertEqual(count, len(observed))
                    if mode == "app":
                        public = worker_result["public_report"]
                        raw = service.artifacts.path / "agent-reply-fixture.md"
                        raw.write_bytes(b"public engine final\n")
                        with patch("fat_fish.work.store.time.time", return_value=1000):
                            service.store.put_artifact(task, public["artifact_id"], {**public, "path": str(raw)})
                        await deliver(service, runtime, task)
                        count += 1
                        self.assertEqual(count, len(observed))
                        auto_reply = list(observed.values())[-1]
                        self.assertIsInstance(auto_reply, WorkAgentReply)
                        self.assertIsNone(auto_reply.reply_to)
                        self.assertEqual("【系统】Agent回复：public engine final", auto_reply.text)
                        self.assertFalse(auto_reply.media)
                    fetched = await handle(service, runtime, source, owner, ["fetch", task], resend=resend)
                    self.assertIsInstance(fetched, DeferredWorkReceipt)
                    self.assertEqual(count + 1, len(observed))
                    full_patch = list(observed.values())[-1].media[0]
                    self.assertEqual(content, Path(full_patch.reference).read_bytes())
                    prepared = await handle(service, runtime, source, owner, ["apply", task],
                                            pending_actions=pending)
                    if applied:
                        self.assertIn("已应用", prepared)
                        self.assertEqual(count + 1, len(observed))
                    else:
                        self.assertIsNone(prepared)
                        self.assertEqual(count + 3, len(observed))
                        attachment, preview = list(observed.values())[-2:]
                        self.assertEqual(content, Path(attachment.media[0].reference).read_bytes())
                        self.assertIsInstance(preview, ApprovalPreview)
                        self.assertIn("确认内容后发送 /confirm", preview.text)
                        if mode == "app":
                            actor_key = owner.principal_id, actor.storage_key
                            _, approval = pending.consume_latest(actor_key, room.storage_key)
                            path.write_bytes(content.replace(b"+b\n", b"+c\n"))
                            denied = await decide_patch(service, runtime, source, owner, approval, approved=True)
                            self.assertIn("已变化", denied)
                            path.write_bytes(content)
                if not applied:
                    with patch("fat_fish.work.delivery.time.time", return_value=1000 + ARTIFACT_RETENTION_SECONDS):
                        expired = await handle(service, runtime, source, owner, ["apply", task],
                                               pending_actions=PendingActions())
                        self.assertIn("没有可应用", expired)

    async def test_admin_can_refetch_only_their_own_shared_screenshot_with_live_grant_and_ttl(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "admin-chat")
            admin = Admission("principal", Role.ADMIN, "open")
            current = admin
            message = MessageEvent(room, actor, "admin-fetch", 1.0, "/work fetch")
            requester = Requester.from_admission(admin, message)
            runtime = SimpleNamespace(send=AsyncMock(), permissions=SimpleNamespace(
                conversation=lambda account, target: current if (account, target) == (actor, room) else None,
            ))
            service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
            origin = {"platform": "qq", "instance": "fixture", "bot": room.bot,
                      "peer": room.peer, "thread": room.thread}
            path = root / "shared-fixture.png"
            path.write_bytes(b"fixture")

            def completed(account, action, params):
                row, _ = service.store.create(str(uuid4()), account, "pc", action, params, origin)
                task, artifact = row["id"], str(uuid4())
                with patch("fat_fish.work.store.time.time", return_value=1000):
                    service.store.event(task, "pc", 1, "succeeded", {"result": {"artifact": {"artifact_id": artifact}}})
                    service.store.put_artifact(task, artifact, {"path": str(path), "content_type": "image/png",
                                                                "filename": path.name})
                return task

            shared = completed(requester, "screen.capture", {"target": "shared"})
            unshared = completed(requester, "screen.capture", {"target": "primary"})
            legacy = completed(requester, "screen.capture", {})
            effect = completed(requester, "effect.play", {"effect": "hearts"})
            another = completed(Requester("other", "other-account", requester.conversation, "global_admin"),
                                "screen.capture", {"target": "shared"})
            another_chat = completed(Requester(requester.principal, requester.account, "other-chat", "global_admin"),
                                     "screen.capture", {"target": "shared"})
            owner = completed(Requester(requester.principal, requester.account, requester.conversation, "owner"),
                              "screen.capture", {"target": "shared"})

            async def resend(task, *, retry, preview_id):
                return await deliver(service, runtime, task, retry=retry, request_id=preview_id)

            with patch("fat_fish.work.delivery.time.time", return_value=1100):
                received = await handle(service, runtime, message, admin, ["fetch", shared], resend=resend)
                self.assertIsInstance(received, DeferredWorkReceipt)
                call = runtime.send.await_args
                self.assertEqual((actor, room), call.args[:2])
                self.assertEqual("image", call.args[2].media[0].kind)
                self.assertTrue(call.kwargs["recheck"]())
                for task in (unshared, legacy, effect, another, another_chat, owner):
                    with self.subTest(task=task), self.assertRaises(PermissionError):
                        await handle(service, runtime, message, admin, ["fetch", task], resend=resend)
                with self.assertRaises(PermissionError):
                    await deliver(service, runtime, legacy, retry=True, request_id="direct-legacy-retry")
                current = Admission(admin.principal_id, Role.MEMBER, "open")
                self.assertFalse(call.kwargs["recheck"]())
                with self.assertRaises(PermissionError):
                    await deliver(service, runtime, shared, retry=True, request_id="after-revocation")
                while_member = current
                with self.assertRaises(PermissionError):
                    await handle(service, runtime, message, while_member, ["fetch", shared], resend=resend)
                current = admin
            with patch("fat_fish.work.delivery.time.time", return_value=1000 + ARTIFACT_RETENTION_SECONDS):
                self.assertIn("已过保留期限", await handle(service, runtime, message, admin,
                                                           ["fetch", shared], resend=resend))
            runtime.send.assert_awaited_once()

    async def test_fetch_resends_once_per_native_request_in_original_private_scope_and_before_expiry(self):
        with TemporaryDirectory() as base:
            base = Path(base)
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            admission = Admission("owner", Role.OWNER, "all")
            current = admission
            native = AsyncMock(return_value={"message_id": -57})
            context = SimpleNamespace(private_dir=None, platform_instance=lambda: SimpleNamespace(
                get_client=lambda: SimpleNamespace(call_action=native)
            ))
            provider = OneBotCommunication(address, room.bot, context)
            provider.outbound_origin = lambda target: "observed" if target == room else None
            provider.healthy = AsyncMock(return_value=True)
            runtime = CommunicationRuntime(SimpleNamespace(require_native_access=lambda _: None), base / "dedup.sqlite")
            runtime.register(provider)
            runtime.connections[address].enabled = True
            runtime.permissions = SimpleNamespace(conversation=lambda account, target: current
                                                  if (account, target) == (actor, room) else None)
            service = WorkService.__new__(WorkService)
            service.store = WorkStore(base / "work.sqlite")
            service.delivery_locks = {}
            gateway = SimpleNamespace(_work_service=service, communication=lambda: runtime, _render_work_agent=None, _render_work_screen=None)
            resend = partial(PlatformGateway._work_delivery, gateway)
            original = MessageEvent(room, actor, "source", 1.0, "/work get safe report.txt")
            requester = Requester.from_admission(admission, original)
            artifact, path = str(uuid4()), base / "download.bin"
            path.write_text("fixture", encoding="utf-8")
            origin = {"platform": "qq", "instance": "fixture", "bot": room.bot,
                      "peer": room.peer, "thread": room.thread}

            def completed(source, at):
                row, _ = service.store.create(source, requester, "pc", "file.get",
                                              {"root": "safe", "path": "report.txt"}, origin)
                with patch("fat_fish.work.store.time.time", return_value=at):
                    service.store.event(row["id"], "pc", 1, "succeeded",
                                        {"result": {"artifact": {"artifact_id": artifact}}})
                    service.store.put_artifact(row["id"], artifact, {"path": str(path), "content_type": "text/plain",
                                                                   "filename": "report.txt"})
                return row["id"]

            task = completed("source", 1000)

            async def fetch(ident, task_id=task[:8], *, conversation=room, owner=admission):
                message = MessageEvent(conversation, actor, ident, 2.0, f"/work fetch {task_id}")
                return await handle(service, runtime, message, owner, ["fetch", task_id], resend=resend)

            with patch("fat_fish.work.delivery.time.time", return_value=1100):
                await resend(task)
                await resend(task)
                self.assertEqual(native.await_count, 1)
                self.assertIsInstance(await fetch("fetch-1"), DeferredWorkReceipt)
                self.assertIsInstance(await fetch("fetch-1"), DeferredWorkReceipt)
                self.assertIsInstance(await fetch("fetch-2"), DeferredWorkReceipt)
                self.assertEqual(native.await_count, 3)
                operation = hashlib.sha256(f"work:{task}:1:True".encode()).hexdigest()
                self.assertEqual(runtime.outbound_receipt_id(room, operation), "-57")
                for call in native.await_args_list:
                    self.assertEqual(call.args, ("send_private_msg",))
                    self.assertEqual(call.kwargs, {"user_id": 456, "message": [
                        {"type": "file", "data": {"file": path.as_uri(), "name": "report.txt"}}]})
                with self.assertRaises(PermissionError):
                    await fetch("other-thread", task, conversation=Conversation(address, room.bot, room.kind,
                                                                          room.peer, "other"))
                self.assertIn("没有匹配", await fetch("other-short", conversation=Conversation(
                    address, room.bot, room.kind, room.peer, "other")))
                current = Admission("different-owner", Role.OWNER, "all")
                self.assertIn("暂时无法", await fetch("changed-binding"))
                current = admission

            with patch("fat_fish.work.delivery.time.time", return_value=1000 + ARTIFACT_RETENTION_SECONDS):
                self.assertIn("已过保留期限", await fetch("expired"))
                self.assertTrue(path.is_file())
                self.assertEqual(native.await_count, 3)

    def test_file_intent_accepts_only_bounded_clues_not_paths(self):
        from fat_fish.work.project_intent import _parse_file_intent

        example = {"action": "find", "terms": ["景深"], "filename_hint": "photo7.jpg"}
        self.assertEqual(_parse_file_intent(example), example)
        for bad in ({"action": "run"}, {"terms": "bad"}, {"terms": ["x"] * 7}, {"terms": [""]},
                    {"filename_hint": "../secret.txt"}, {"filename_hint": "file.txt:stream"},
                    {"filename_hint": "x" * 121}, {"filename_hint": None}):
            self.assertIsNone(_parse_file_intent({**example, **bad}))

    async def test_exact_attachment_delivery_requires_intent_and_matching_target(self):
        from fat_fish.work.project_intent import natural_file_intent, WorkFileArgumentError

        async def decide(text, root, result):
            with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", AsyncMock(return_value=result)):
                return await natural_file_intent(None, None, "file.find", {"root": root, "query": "sample.txt"},
                                                 text, None, None, None)
        text = "请把 reports 目录里的 sample.txt 发给我"
        self.assertEqual((await decide(text, "reports", {"action": "get"}))[0], "file.get")
        for root, result in (("other", {"action": "get"}), ("reports", None), ("reports", {"action": "clarify"})):
            with self.assertRaises(WorkFileArgumentError):
                await decide(text, root, result)

    def task(self, *, action="device.status", state="succeeded", result=None):
        return {"id": "task-fixture", "action": action, "state": state, "role": "owner", "seq": 2,
                "result": json.dumps(result), "code": None}

    async def test_quick_completed_result_uses_only_the_prefixed_proactive_reply(self):
        finished = self.task(result={"desktop_ready": True, "free_bytes": 1024 ** 3})
        service = SimpleNamespace(progress_event=AsyncMock(), store=SimpleNamespace(get=lambda task: finished),
                                  task_lock=lambda _: asyncio.Lock(), cancel_requests={})
        self.assertIsInstance(submission_receipt(service, self.task(state="pending_submit")), DeferredWorkReceipt)
        runtime = SimpleNamespace(send=AsyncMock())
        with patch("fat_fish.work.delivery.resolve", return_value=("requester", "private")):
            await deliver_progress(service, runtime, finished["id"])
            runtime.send.assert_not_awaited()
            await _deliver(service, runtime, finished["id"], retry=False)
        reply = runtime.send.await_args.args[2]
        self.assertTrue(reply.text.startswith("【系统】电脑任务"))
        self.assertIn("交互桌面", reply.text)

    async def test_progress_is_scheduled_at_six_seconds_and_reconnect_does_not_duplicate_timer(self):
        service = WorkService.__new__(WorkService)
        service.progress_event = AsyncMock()
        service.progress_tasks = set()
        service.callbacks = set()
        row = dict(self.task(action="agent.run", state="pending_submit"), created=100)
        service.store = SimpleNamespace(get=lambda _: row)
        with patch("fat_fish.work.service.time.time", return_value=100), patch(
                "fat_fish.work.service.asyncio.sleep", new_callable=AsyncMock) as timer:
            service.schedule_progress(row)
            service.schedule_progress(row)
            await asyncio.gather(*tuple(service.callbacks))
        timer.assert_awaited_once_with(6)
        service.progress_event.assert_awaited_once_with(row["id"])

    async def test_progress_guard_tracks_completion_and_leaves_human_prompts_alone(self):
        running = self.task(action="script.run", state="running")
        service = SimpleNamespace(store=SimpleNamespace(get=lambda task: running), task_lock=lambda _: asyncio.Lock(),
                                  cancel_requests={})
        runtime = SimpleNamespace(send=AsyncMock())
        with patch("fat_fish.work.delivery.resolve", return_value=("requester", "private")):
            await deliver_progress(service, runtime, running["id"])
            call, persona = runtime.send.await_args_list
            self.assertIn("仍在处理中", call.args[2].text)
            self.assertTrue(call.args[2].text.startswith("【系统】"))
            self.assertNotIn("【系统】", persona.args[2].text)
            self.assertNotEqual(call.args[3], persona.args[3])
            self.assertTrue(call.kwargs["recheck"]())
            running["state"] = "waiting_approval"
            self.assertFalse(call.kwargs["recheck"]())
            await deliver_progress(service, runtime, running["id"])
            self.assertEqual(2, runtime.send.await_count)

    async def test_fast_cancel_while_control_send_is_in_progress_only_delivers_final_state(self):
        with TemporaryDirectory() as temporary:
            progress, completed = AsyncMock(), AsyncMock()
            service = WorkService(Path(temporary), {"worker_id": "pc", "token_sha256": "a" * 64},
                                  progress=progress, event=completed)
            address = ProviderId("qq", "fixture")
            actor = Account(address, "456")
            room = Conversation(address, "123", ChatKind.PRIVATE, actor.subject, "fixture")
            admission = Admission("owner", Role.OWNER, "all")
            message = MessageEvent(room, actor, "cancel", 1.0, "/work cancel")
            requester = Requester.from_admission(admission, message)
            row, _ = service.store.create("source", requester, "pc", "script.run", {}, {})
            task = row["id"]
            service.store.event(task, "pc", 1, "running", {})

            async def send(kind, **kwargs):
                if kind == "task.cancel":
                    await service.receive(link, frame("task.event", task_id=task, seq=2, state="cancelled"))

            link = SimpleNamespace(worker_id="pc", send=send, socket=SimpleNamespace(close=AsyncMock()))
            service.transport.link = link
            result = await handle(service, None, message, admission, ["cancel", task])
            self.assertIsInstance(result, DeferredWorkReceipt)
            await asyncio.gather(*tuple(service.callbacks))
            completed.assert_awaited_once_with(task)
            progress.assert_not_awaited()
            self.assertNotIn(task, service.cancel_requests)
            self.assertEqual("cancelled", service.store.get(task)["state"])
            await service.close()

    async def test_cancel_has_its_own_timer_and_does_not_repeat_an_initial_progress_receipt(self):
        with TemporaryDirectory() as temporary:
            progress = AsyncMock()
            service = WorkService(Path(temporary), {"worker_id": "pc", "token_sha256": "a" * 64}, progress=progress)
            wire = AsyncMock()
            service.transport.link = SimpleNamespace(worker_id="pc", send=wire, socket=SimpleNamespace(close=AsyncMock()))
            requester = Requester("owner", "account", "chat", "owner")
            with patch("fat_fish.work.service.time.time", return_value=100), patch(
                    "fat_fish.work.service.asyncio.sleep", new_callable=AsyncMock) as timer:
                row, _ = service.store.create("source", requester, "pc", "script.run", {}, {})
                task = row["id"]
                service.store.event(task, "pc", 1, "running", {})
                service.schedule_progress(row)
                await asyncio.gather(*tuple(service.callbacks))
                progress.assert_awaited_once_with(task)
                await service.control(requester, task, "task.cancel")
                await service.control(requester, task, "task.cancel")
                await asyncio.gather(*tuple(service.callbacks))
                self.assertEqual([call.args for call in timer.await_args_list], [(6,), (6,)])
                self.assertEqual([call.kwargs for call in progress.await_args_list], [{}, {"cancelling": True}])
                wire.assert_awaited_once_with("task.cancel", task_id=task)
            await service.close()

    async def test_delayed_cancel_receipt_rechecks_terminal_state_at_platform_submission(self):
        row = self.task(action="script.run", state="running")
        service = SimpleNamespace(store=SimpleNamespace(get=lambda task: row), task_lock=lambda _: asyncio.Lock(),
                                  cancel_requests={})
        runtime = SimpleNamespace(send=AsyncMock())
        with patch("fat_fish.work.delivery.resolve", return_value=("requester", "private")):
            await deliver_progress(service, runtime, row["id"])
            initial = runtime.send.await_args
            service.cancel_requests[row["id"]] = 100
            self.assertFalse(initial.kwargs["recheck"]())
            self.assertTrue(row["state"] == "running")  # Worker need not emit an intermediate cancellation event.

            async def submit(actor, room, message, operation, *, proactive, recheck):
                self.assertTrue(recheck())
                row["state"] = "cancelled"
                self.assertFalse(recheck())

            runtime.send.side_effect = submit
            await deliver_progress(service, runtime, row["id"], cancelling=True)
            cancellation = runtime.send.await_args
            self.assertNotEqual(initial.args[3], cancellation.args[3])
            self.assertIn("正在取消", cancellation.args[2].text)
            await deliver_progress(service, runtime, row["id"], cancelling=True)
            self.assertEqual(3, runtime.send.await_count)


class AgentReportBoundary(unittest.TestCase):
    def test_public_answer_threshold_and_metadata(self):
        from fat_fish.work.context import inline_agent_report
        with TemporaryDirectory() as directory:
            path = Path(directory) / "agent-reply.md"
            for length in (1499, 1500, 1501):
                for ending in ("\n", "\r\n"):
                    body = "鱼" * (length - 1) + "🐟"
                    report = (body + "\n\n---\n\n- 模型 `gpt-6.2-sol`\n- 思考强度 `medium`\n").replace("\n", ending)
                    raw = report.encode()
                    path.write_bytes(raw)
                    meta = dict(filename=path.name, sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
                    stored = dict(meta, path=str(path))
                    expected = f"Agent回复：{body}\n\n模型：gpt-6.2-sol\n思考强度：medium" if length <= 1500 else None
                    self.assertEqual(expected, inline_agent_report(meta, stored))
                    path.write_bytes(b"x" * len(raw))
                    self.assertIsNone(inline_agent_report(meta, stored))
