"""Private screenshots of named windows, including interactive disambiguation."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission
from fat_fish.work.approvals import respond
from fat_fish.work.commands import describe, direct, handle
from fat_fish.work.screens import resolve_application
from fat_fish.work.security import TRUSTED_GROUP, Requester, authorize
from fat_fish.work.service import Origin, WorkService


class WindowCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        private = self.enterContext(tempfile.TemporaryDirectory())
        self.service = WorkService(Path(private), {"worker_id": "pc", "token_sha256": "0" * 64})
        self.send = AsyncMock()
        self.service.transport.link = SimpleNamespace(
            worker_id="pc", capabilities={"screen.capture"}, send=self.send)
        platform = ProviderId("qq", "fixture")
        actor = Account(platform, "123")
        room = Conversation(platform, "456", ChatKind.PRIVATE, actor.subject, actor.subject)
        self.message = MessageEvent(room, actor, "789", 1, "/work screenshot window:Typora describe")
        self.owner = Admission("owner", Role.OWNER, "private")
        self.runtime = SimpleNamespace(
            identities=SimpleNamespace(authorization_revision=lambda: 17),
            authorize=lambda message: self.owner, outbound_receipt_id=lambda room, operation: "question")

    async def test_owner_selects_one_window_and_gets_its_ocr(self):
        await handle(self.service, self.runtime, self.message, self.owner, ["screenshot", "window:Typora", "describe"])
        self.send.assert_awaited_once()
        submit = self.send.await_args.kwargs
        self.assertEqual("screen.capture", submit["action"])
        self.assertEqual({"target": "window:Typora", "describe": True}, submit["params"])
        self.assertEqual(330, submit["limits"]["timeout_seconds"])
        task, request = submit["task_id"], str(uuid4())
        self.service.store.event(task, "pc", 1, "waiting_input", {"result": {
            "prompt": "请选择要截图的窗口，回复序号：1. 甲 2. 乙", "request_id": request,
            "digest": "1" * 64, "expires_at": time.time() + 300}})
        reply = replace(self.message, reply_to="question", text="2")
        answer = await respond(self.service, self.runtime, None, reply, self.owner)
        self.assertIn("已转交", answer)
        self.send.assert_awaited_with("task.answer", task_id=task, request_id=request, answer="2")
        self.service.store.event(task, "pc", 2, "succeeded", {"result": {
            "foreground_title": "乙", "window_target": True, "visible_text": ["乙窗口内容"]}})
        row = self.service.store.get(task)
        receipt = describe(row, details=True)
        self.assertNotIn("乙窗口内容", receipt)
        self.assertNotIn("前台", receipt)
        self.assertNotIn("乙窗口内容", describe(dict(row, role="global_admin"), details=True))

    async def test_unbound_choices_are_local_live_and_never_forwarded(self):
        requester = Requester.from_admission(self.owner, self.message)
        async def attempt(text):
            return await respond(self.service, self.runtime, None, replace(self.message, text=text), self.owner)

        def waiting(actor, *, seconds=90):
            row, _ = self.service.store.create(str(uuid4()), actor, "pc", "screen.capture",
                                               {"target": "window:Editor"}, vars(Origin.from_message(self.message)))
            self.service.store.event(row["id"], "pc", 1, "waiting_input", {"result": {
                "prompt": "请选择窗口", "choices": ["甲", "乙"], "request_id": str(uuid4()),
                "digest": "a" * 64, "expires_at": time.time() + seconds}})
            return row["id"]

        waiting(replace(requester, conversation="other"))
        waiting(replace(requester, account="other"))
        waiting(replace(requester, principal="other"))
        waiting(requester, seconds=-1)
        self.assertIsNone(await attempt("2"))
        task = waiting(requester)
        self.assertIsNone(await attempt("7"))
        self.assertIsNone(await attempt("其他话题"))
        self.assertIn(task[:8], await attempt("乙"))
        notice = await handle(self.service, self.runtime, self.message, self.owner, ["answer", task, "2"],
                              natural=True, original_text="2")
        self.assertIn("请引用", notice)
        waiting(requester)
        self.assertIn("多项", await attempt("2"))
        self.send.assert_not_awaited()
        await handle(self.service, self.runtime, self.message, self.owner, ["answer", task[:8], "2"])
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.kwargs["task_id"], task)

    async def test_natural_direct_name_and_ambiguity_do_not_fall_back_to_desktop(self):
        await handle(self.service, self.runtime, self.message, self.owner, ["screenshot", "Typora"],
                     natural=True, original_text="截一下 Typora")
        submit = self.send.await_args.kwargs
        self.assertEqual({"target": "Typora"}, submit["params"])
        self.assertEqual(330, submit["limits"]["timeout_seconds"])
        task = submit["task_id"]
        self.service.store.event(task, "pc", 1, "failed", {"code": "target_ambiguous"})
        self.assertIn("多个窗口", describe(self.service.store.get(task), details=True))
        self.send.assert_awaited_once()
        for args in (["screenshot"], ["screenshot", "describe"], ["screenshot", "window:", "describe"],
                     ["screenshot", "shared", "describe"], ["screenshot", "desktop", "describe"]):
            with self.assertRaises(ValueError):
                direct(args, natural=True)
        self.assertEqual({"target": "window:Visual Studio Code", "describe": True},
                         direct(["screenshot", 'window:"Visual', 'Studio', 'Code"', "describe"])[1])

    async def test_natural_alias_model_sees_only_requested_app_name(self):
        model = AsyncMock(return_value=SimpleNamespace(
            completion_text='{"app_aliases":["Notepad","notepad.exe"]}'))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=model)))
        await handle(self.service, self.runtime, self.message, self.owner, ["screenshot", "window:记事本", "describe"],
                     natural=True, original_text="把记事本截给我，告诉我加粗的内容", intent_context=context,
                     intent_origin="private")
        self.assertEqual(self.send.await_args.kwargs["params"],
                         {"target": "window:记事本", "describe": True, "app_aliases": ["Notepad"]})
        model.assert_awaited_once()
        call = model.await_args.kwargs
        self.assertEqual(json.loads(call["prompt"]), {"应用称呼": "记事本"})
        self.assertEqual(call["contexts"], [])
        self.assertIsNone(call["func_tool"])

    async def test_title_slash_and_unverified_names_bypass_alias_classifier(self):
        context = SimpleNamespace(get_using_provider_async=AsyncMock())
        for target, source in (("title:工作草稿", "截一下工作草稿"), ("primary", "截主屏"),
                               ("window:Notepad", "截记事本"), ("window:C:/temp", "截 C:/temp"),
                               ("shared", "共享"), ("window:token=12345", "截 token=12345")):
            params = await resolve_application({"target": target}, source, context, "private")
            self.assertEqual(params, {"target": target.replace("title:", "window:")})
        await handle(self.service, self.runtime, self.message, self.owner, ["screenshot", "window:Typora"],
                     natural=False, original_text=self.message.text, intent_context=context, intent_origin="private")
        context.get_using_provider_async.assert_not_awaited()

    async def test_uncertain_unavailable_or_invalid_alias_never_replaces_target(self):
        model = AsyncMock()
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=model)))
        params = {"target": "编辑器"}
        for value in ([], ["编辑器"], ["primary"], ["a", "b", "c"], ["folder/example.exe"],
                      ["Other", "desktop"], ["app", None], "Other"):
            model.return_value = SimpleNamespace(completion_text=json.dumps({"app_aliases": value}))
            self.assertEqual(params, await resolve_application(params, "截编辑器", context, "private"))
        model.side_effect = TimeoutError
        self.assertEqual(params, await resolve_application(params, "截编辑器", context, "private"))

    async def test_owner_private_only_and_no_foreground_ocr_substitution(self):
        requester = Requester.from_admission(self.owner, self.message)
        origin = Origin.from_message(self.message)
        action, params = direct(["screenshot", "Typora", "describe"])
        for role in ("global_admin", TRUSTED_GROUP):
            with self.assertRaises(PermissionError):
                authorize(replace(requester, role=role), action, params)
        with self.assertRaises(PermissionError):
            await self.service.submit(requester, "unsafe", action, params, replace(origin, kind="group"))
        self.send.assert_not_awaited()
