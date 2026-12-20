import asyncio
from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fat_fish.adapters.astrbot_communication import QQ, convert, filter_native_chat_outline
from fat_fish.communication.model import (
    Account, Capability, ChatKind, Conversation, MessageRetraction, NativeReplyReceipt, NotSubmitted, Outgoing,
    ProviderId,
)
from fat_fish.core.identity import IdentityDirectory, Role
from fat_fish.gateway.platform_gateway import PlatformGateway


class At:
    def __init__(self, target):
        self.qq = target


class Reply:
    def __init__(self, ident, sender):
        self.id = ident
        self.sender_id = sender


class NativeBot:
    async def call_action(self, action):
        if action != "get_friend_list":
            raise AssertionError(action)
        return [{"user_id": 32}]


class NativeEvent:
    def __init__(self, platform="lark", instance="office", sender="32", bot="900",
                 group="", ident="42", text="你好", parts=(), raw=None, thread=None):
        self.platform, self.instance, self.sender, self.bot_id = platform, instance, sender, bot
        self.group, self.session_id = group, thread or group or sender
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id=ident, timestamp=1771000000,
                                           raw_message=raw or {})
        self.parts = list(parts)
        self.extra = {}
        self.bot = NativeBot()
        self.sent = []
        self.stopped = False

    def get_platform_name(self):
        return self.platform

    def get_platform_id(self):
        return self.instance

    def get_sender_id(self):
        return self.sender

    def get_self_id(self):
        return self.bot_id

    def get_group_id(self):
        return self.group

    def get_messages(self):
        return self.parts

    def is_private_chat(self):
        return not self.group

    @property
    def unified_msg_origin(self):
        kind = "GroupMessage" if self.group else "FriendMessage"
        return f"{self.instance}:{kind}:{self.session_id}"

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return text

    async def send(self, message):
        self.sent.append(message)


class ControlledProvider:
    capabilities = frozenset({Capability.TEXT, Capability.PUSH})

    def __init__(self, address, bot="900"):
        self.address = address
        self.bot = bot
        self.active = False
        self.fail = False
        self.deliveries = []

    async def start(self):
        if self.fail:
            raise ConnectionError("offline")
        self.active = True

    async def stop(self):
        self.active = False

    async def healthy(self):
        return self.active and not self.fail

    async def send_checked(self, target, message, allowed):
        if not allowed():
            raise NotSubmitted("revoked before submission")
        await self.send(target, message)

    async def send(self, target, message):
        if self.fail:
            raise ConnectionError("offline")
        self.deliveries.append((target, message))


class VerifiedProvider(ControlledProvider):
    verification_capabilities = frozenset({"private-message"})

    async def verify_account(self, event):
        if event.conversation.kind is ChatKind.PRIVATE and not event.reply_to and not event.media:
            return event.sender
        return None


class RetractionProvider(VerifiedProvider):
    capabilities = VerifiedProvider.capabilities | {Capability.RETRACT}

    def convert_retraction(self, native_event):
        conversation, subject, message_id = native_event
        return MessageRetraction(conversation, Account(self.address, subject), message_id)

    async def verify_retraction(self, notice):
        return self.active and not self.fail


def create_test_provider(address, bot, context, config):
    provider = VerifiedProvider(address, bot)
    provider.fail = config["fail"]
    return provider


class MemoryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from fat_fish.memory.gateway_runtime import GatewayMemory
        self.bridge = GatewayMemory(SimpleNamespace(path=Path("gateway.json")))
        self.bridge.options = Mock(return_value={"enabled": True})
        self.bridge._turn = Mock(return_value=(Mock(), Mock(), lambda: True))
        self.bridge.scope = Mock(return_value=SimpleNamespace(kind="private"))
        self.runtime = AsyncMock(ready=True)
        self.runtime.enabled.return_value = True
        self.factory = self.enterContext(patch("fat_fish.memory.gateway_runtime.MemoryRuntime",
                                               return_value=self.runtime))
        self.addAsyncCleanup(self.bridge.close)

    async def status(self):
        return await self.bridge.command(None, Mock(), Mock(), ["memory", "status"])

    async def test_command_retries_once_after_backoff(self):
        self.runtime.start.side_effect = [ConnectionError(), None]
        await self.bridge.start()
        self.assertIn("不可用", await self.status())
        self.factory.assert_called_once()
        self.bridge._retry_at = 0
        results = await asyncio.gather(self.status(), self.status())
        self.assertEqual(results, ["长期记忆已开启。"] * 2)
        self.assertEqual(self.factory.call_count, 2)
        self.runtime.close.assert_awaited_once()

    async def test_close_cancels_background_recovery(self):
        self.runtime.start.side_effect = ConnectionError()
        await self.bridge.start()
        self.bridge._retry_at = 0
        self.runtime.start.side_effect = asyncio.Event().wait
        event = Mock()
        event.get_extra.return_value = None
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        self.assertIn("长期记忆不可用或已暂停", request.system_prompt)
        await asyncio.sleep(0)
        self.assertEqual(self.factory.call_count, 2)
        await self.bridge.close()
        self.assertIn("不可用", await self.status())
        self.assertEqual(self.factory.call_count, 2)
        self.assertEqual(self.runtime.close.await_count, 2)

    async def test_disabled_configuration_stays_idle(self):
        self.bridge.options.return_value = {}
        await self.bridge.start()
        self.assertIn("不可用", await self.status())
        self.factory.assert_not_called()


class VerifiedIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gateway = PlatformGateway(private=Path(tmp.name))
        self.gateway.chat_settings.save({"global_features": {"naturalcommand": True}})
        self.runtime = self.gateway.communication()
        self.ids = self.runtime.identities
        self.providers = (ProviderId("lark", "office"), QQ, ProviderId("synthetic", "third"))
        for address in self.providers:
            self.runtime.register(VerifiedProvider(address))
            await self.runtime.enable(address)
        self.sequence = 0
        from test_memory_runtime import FaultBackend

        self.memory_backend = FaultBackend()
        self.memory_path = Path(tmp.name) / "memory-governance.sqlite3"
        await self.start_memory(self.gateway)

    async def start_memory(self, gateway):
        from fat_fish.memory.runtime import MemoryRuntime

        memory = MemoryRuntime(self.memory_path, lambda: self.memory_backend,
                               authorize_source=gateway.memory_bridge.authorize_source)
        await memory.start()
        gateway.memory_bridge.runtime = memory
        gateway.memory_bridge.loop = asyncio.get_running_loop()
        self.addAsyncCleanup(memory.close)

    async def wait_for_memory(self, account, query):
        room = Conversation(account.provider, "900", ChatKind.PRIVATE, account.subject, account.subject)
        bridge = self.gateway.memory_bridge
        scope = bridge.scope(room, self.ids.principal_id(account))
        for _ in range(60):
            evidence = await bridge.runtime.recall(query, (scope,))
            if any(query in item.text for item in evidence):
                return
            await asyncio.sleep(.025)
        self.fail(f"Memory did not publish: {query}")

    async def event(self, account, text, *, group="", message_id=None, mentions=(), proposal=None, persona_text=None):
        self.sequence += 1
        address = account.provider
        platform = "aiocqhttp" if address == QQ else address.platform
        event = NativeEvent(platform, address.instance, sender=account.subject, text=text,
                            group=group, ident=message_id or str(self.sequence), parts=[At(x) for x in mentions])

        async def downstream():
            request = SimpleNamespace(system_prompt="")
            await self.gateway.memory_bridge.augment(event, request)
            event.recalled = request.system_prompt
            turn = event.get_extra("_ffa_management_turn")
            if proposal is not None and turn is not None and turn.available():
                event.tool_result = await turn.call(proposal[0], list(proposal[1:]))
            if persona_text:
                event.set_extra("_ffa_management_persona_text", persona_text)
            await event.send("response")

        await self.gateway.run(event, downstream)
        return event

    async def test_unlink_by_platform_targets_only_the_signed_in_principal(self):
        owner = Account(QQ, "31")
        member = Account(QQ, "32")
        lark = Account(self.providers[0], "ou_member")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        self.ids.confirm(lark, self.ids.invite(member, member, lark))

        owner_attempt = await self.event(owner, "/unlink lark")
        self.assertIn("没有在这个平台绑定账号", owner_attempt.sent[0])
        preview = await self.event(member, "/unlink 飞书")
        self.assertIn("将解绑 飞书 账号 ou_member", preview.sent[0])
        self.assertNotIn(lark.provider.instance, preview.sent[0])
        self.assertEqual(self.ids.principal_id(lark), self.ids.principal_id(member))

        receipt = await self.event(member, "/confirm")
        self.assertIn("已解绑目标账号", receipt.sent[0])
        self.assertIsNone(self.ids.principal_id(lark))
        self.assertEqual(self.ids.resolve(member)[1], Role.MEMBER)

    async def test_explicit_unlink_confirmation_cannot_revoke_reassigned_account(self):
        owner = Account(QQ, "31")
        member = Account(QQ, "32")
        lark = Account(self.providers[0], "ou_member")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.confirm(lark, self.ids.invite(owner, owner, lark))
        await self.event(owner, "/unlink lark")
        self.ids.unlink(owner, lark)
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        self.ids.confirm(lark, self.ids.invite(member, member, lark))

        receipt = await self.event(owner, "/confirm")
        self.assertIn("绑定状态或权限已变化", receipt.sent[0])
        self.assertEqual(self.ids.principal_id(lark), self.ids.principal_id(member))

    async def test_revoked_memory_regenerates_once_without_stale_reply(self):
        from unittest.mock import AsyncMock

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, text="我刚才说过什么")
        bridge = self.gateway.memory_bridge

        async def downstream():
            event.set_extra("_ffa_memory_evidence", ("revoked",))
            await event.send("失效记忆内容")
            await event.send("另一条失效记忆内容")

        with patch.object(bridge, "reply_valid", new=AsyncMock(return_value=False)), patch(
            "fat_fish.gateway.platform_gateway.render", new=AsyncMock(return_value="我暂时无法确认"),
        ) as regenerate:
            await self.gateway.run(event, downstream)
        regenerate.assert_awaited_once()
        self.assertEqual(regenerate.await_args.args[3], {"当前消息": "我刚才说过什么"})
        self.assertEqual(event.sent, ["我暂时无法确认"])

    async def test_confirmed_web_read_is_available_only_to_linked_private_identity(self):
        owner = Account(QQ, "31")
        lark = Account(self.providers[0], "32")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        principal = self.ids.principal_id(owner)
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, text="私下请帮我查阅这一页")
        url = "https://example.org/reference"

        async def downstream():
            event.set_extra("_ffa_verified_public_pages", ((url, "示例参考页"),))
            await event.send("已经阅读")

        await self.gateway.run(event, downstream)
        bridge = self.gateway.memory_bridge
        private = bridge.scope(Conversation(lark.provider, "900", ChatKind.PRIVATE, lark.subject, lark.subject),
                               principal)
        for _ in range(60):
            evidence = await bridge.runtime.recall("示例参考页", (private,), principal=principal,
                                                   purpose="private_chat")
            if evidence:
                break
            await asyncio.sleep(.025)
        item, = evidence
        self.assertEqual(item.source_kind, "public_activity")
        self.assertEqual(item.source_ref, url)
        self.assertNotIn("私下请帮我", item.text)
        unrelated = bridge.scope(Conversation(lark.provider, "900", ChatKind.PRIVATE, lark.subject, lark.subject),
                                 "other")
        self.assertEqual(await bridge.runtime.recall("示例参考页", (unrelated,), principal="other",
                                                     purpose="private_chat"), [])

    async def test_delivered_native_replies_and_media_reach_next_turn(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = await self.event(owner, "上一条")
        key = self.ids.principal_id(owner), convert(event).conversation.storage_key
        file = type("File", (), {"name": "目录/材料.docx", "url": "private-url"})()
        self.gateway._record_native_output(key, SimpleNamespace(chain=[file]), "")
        followup = await self.event(owner, "你刚才发了什么")
        context = str(followup.get_extra("_ffa_timed_program_receipts"))
        self.assertIn("助手回复：response", context)
        self.assertIn("材料.docx", context)
        self.assertNotIn("private-url", context)
        self.assertNotIn("目录/", context)
        self.assertEqual(followup.get_extra("_ffa_command_intent_receipts"), ())

    async def test_command_receipts_reach_later_chat(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        await self.event(owner, "/personal 简短")
        event = await self.event(owner, "把回复改回标准长度", proposal=("personal", "标准"))
        self.assertEqual(len(event.sent), 1)
        self.assertTrue(event.sent[0].startswith("【系统】"))
        followup = await self.event(owner, "刚才改了什么")
        receipts = followup.get_extra("_ffa_recent_command_receipts")
        self.assertEqual(len(receipts), 2)
        self.assertIn("简短", receipts[0])
        self.assertIn("标准", receipts[1])

    async def test_delivered_program_receipts_reach_plain_chat_within_original_scope(self):
        from fat_fish.communication.model import Media, Outgoing

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        original = await self.event(owner, "请列出候选")
        room = convert(original).conversation
        principal = self.ids.principal_id(owner)
        text = "【系统】B 站搜索第 1 页。\n第一条是探险故事。"
        self.gateway._record_program_receipt(principal, room, Outgoing(
            text, media=(Media("file", "private-file-metadata"),),
        ))
        self.gateway._record_program_receipt(principal, room, "请使用 /link " + "A" * 43)
        followup = await self.event(owner, "第一条讲什么")
        receipt, = followup.get_extra("_ffa_recent_command_receipts")
        self.assertIn("第一条是探险故事", receipt)
        timed = followup.get_extra("_ffa_timed_program_receipts")
        self.assertIn("助手回复：response", [item["回执"] for item in timed])
        timed_receipt = timed[-1]
        self.assertEqual(timed_receipt["回执"], receipt)
        self.assertGreaterEqual(timed_receipt["距本轮约几秒"], 0)
        self.assertNotIn("private-file-metadata", receipt)
        self.assertNotIn("A" * 43, repr(followup.get_extra("_ffa_command_intent_receipts")))
        other = Conversation(QQ, "900", ChatKind.PRIVATE, owner.subject, owner.subject)
        self.assertEqual(self.gateway._followup_receipts((principal, other.storage_key), "第一条讲什么"), [])
        self.assertEqual(self.gateway._followup_receipts(("another-principal", room.storage_key), "第一条讲什么"), [])

    async def test_work_attachments_stay_in_private_chat_context_with_system_results(self):
        from fat_fish.communication.model import Media
        from fat_fish.work.context import ReceivedWorkFile, WorkFileReply

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        original = await self.event(owner, "稍后提交文件")
        room = convert(original).conversation
        principal = self.ids.principal_id(owner)
        self.gateway._record_program_receipt(principal, room, ReceivedWorkFile("input.txt", "original input"))
        self.gateway._record_program_receipt(principal, room, WorkFileReply(
            "【系统】检查已完成。", (Media("file", "private-file-location", filename="output.txt"),),
            excerpt="checked output",
        ))
        self.gateway._record_program_receipt(principal, room, "【系统】本机已在线。")
        followup = await self.event(owner, "刚才文件里是什么")
        context = "\n".join(followup.get_extra("_ffa_recent_command_receipts"))
        for item in ("input.txt", "original input", "output.txt", "checked output", "本机已在线"):
            self.assertIn(item, context)
        self.assertNotIn("private-file-location", context)

    async def test_natural_work_sends_an_exact_requested_file_without_submitting_a_search(self):
        classifier = patch("fat_fish.commands.contextual_intent.classify_scoped_intent",
                           AsyncMock(side_effect=[{'action': 'get'}, {'action': 'find'}]))
        classifier.start()
        self.addCleanup(classifier.stop)
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        async def deferred_row(requester, source, action, params, origin, **options):
            return {"id": "test-task", "state": "queued", "action": action, "params": json.dumps(params)}

        submit = AsyncMock(side_effect=deferred_row)
        self.gateway._work_service = SimpleNamespace(submit=submit, progress_event=AsyncMock())
        proposal = ("work", "find", "reports", "sample.txt")
        delivered = await self.event(owner, "请把 reports 目录里的 sample.txt 发给我", proposal=proposal)
        submit.assert_awaited_once()
        self.assertEqual("deferred", delivered.tool_result["delivery"])
        self.assertIn("电脑任务已提交", delivered.tool_result["receipt"])
        self.assertIn("不能据此判断", delivered.tool_result["receipt"])
        self.assertEqual(submit.await_args.args[2:4], ("file.get", {"root": "reports", "path": "sample.txt"}))
        submit.reset_mock()
        searched = await self.event(owner, "帮我在 reports 目录里查找 sample.txt", proposal=proposal)
        self.assertEqual("deferred", searched.tool_result["delivery"])
        self.assertEqual(submit.await_args.args[2:4], ("file.find", {"root": "reports", "query": "sample.txt"}))

    async def test_work_origin_distinguishes_native_slash_from_rewritten_natural_command(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_:
                           {"id": "fixture", "action": action, "params": json.dumps(params)})
        self.gateway._work_service = SimpleNamespace(submit=submit, progress_event=AsyncMock())
        self.enterContext(patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value={"action": "new"}))
        natural = await self.event(owner, "请帮我检查项目", proposal=("work", "agent", "codex", "safe", "检查"))
        self.assertEqual("deferred", natural.tool_result["delivery"])
        self.assertIs(submit.await_args.args[4].natural, True)
        await self.event(owner, "/work agent codex safe 检查")
        self.assertEqual(2, submit.await_count)
        self.assertIs(submit.await_args.args[4].natural, False)

    async def test_natural_codex_continuation_uses_original_intent_and_waits_for_ordered_result(self):
        from dataclasses import replace

        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="81"))
        requester = Requester.from_admission(self.runtime.authorize(source), source)
        service = WorkService(self.gateway.path.parent / "session-work", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", capabilities={"agent.run", "agent.sessions"},
                                                 send=AsyncMock(), socket=SimpleNamespace(close=AsyncMock()))
        self.runtime.connections[QQ].provider.capabilities |= {Capability.QUOTE}

        def prior(event, engine, alias, who=requester, worker="pc"):
            row, _ = service.store.create(event, who, worker, "agent.run", {
                "engine": engine, "workspace_id": alias, "mode": "app", "goal": "上一轮",
            }, vars(Origin.from_message(source)))
            service.store.event(row["id"], worker, 1, "succeeded", {"result": {"can_continue": True}})
            return row["id"]

        codex = prior("codex-source", "codex", "lab-codex")
        prior("dsh-source", "dsh", "lab-dsh")
        prior("other-scope", "codex", "stranger", replace(requester, principal="another"))
        prior("other-worker", "codex", "old-machine", worker="retired")
        goal = "复述上一轮验收码，再加 THREAD_MARKER_B。请用三句简短的话说明结果，每句单独一段。"
        wording = "让 Codex 在刚才那个原会话继续，使用low思考强度。" + goal
        proposed = ("work", "agent", "dsh", "app", "--effort", "high", "codex", goal)
        continuation = {"action": "resume", "engine": "codex", "effort": "low", "segments": 3}
        verify = self.enterContext(patch("fat_fish.commands.contextual_intent.classify_scoped_intent", side_effect=[
            continuation, {"action": "resume", "engine": "dsh", "workspace": "lab-codex"},
            continuation, {"action": "new", "engine": "codex", "effort": "high"},
        ]))
        result = await self.event(owner, wording, proposal=proposed)
        self.assertEqual("deferred", result.tool_result["delivery"])
        self.assertEqual([], result.sent)
        last = service.transport.link.send.await_args.kwargs
        self.assertEqual(last["params"], {"engine": "codex", "mode": "app", "workspace_id": "lab-codex",
                                          "effort": "low", "goal": goal, "resume_task_id": codex})
        self.assertEqual(3, json.loads(service.store.get(last["task_id"])["origin"])["summary_segments"])
        service.store.event(last["task_id"], "pc", 1, "succeeded", {"result": {
            "summary": "第一句。第二句。第三句。", "can_continue": True,
        }})
        self.gateway._render_work_agent = AsyncMock(return_value="上一轮已复述。新的标记补上了。两项都已核对。")
        await self.gateway._work_delivery(last["task_id"])
        await self.gateway._work_delivery(last["task_id"])
        self.assertEqual(3, self.gateway._render_work_agent.await_args.kwargs["segments"])
        outputs = [outgoing.text for _, outgoing in self.runtime.connections[QQ].provider.deliveries]
        self.assertEqual(4, len(outputs))
        self.assertIn("【系统】", outputs[0])
        self.assertEqual(["上一轮已复述。", "新的标记补上了。", "两项都已核对。"], outputs[1:])

        missing = await self.event(owner, "让 DSH 在 lab-codex 的原会话继续。",
                                   proposal=("work", "agent", "codex", "lab-codex", "继续"))
        self.assertIn("没有找到", missing.tool_result["receipt"])
        self.assertEqual(2, len(missing.sent))
        self.assertIn("【系统】", missing.sent[0])
        self.assertEqual("这次没能提交电脑任务。", missing.sent[1])
        invalid = await self.event(owner, "帮我开一个 Codex 任务", proposal=("work", "agent"))
        self.assertEqual(2, len(invalid.sent))
        self.assertIn("【系统】", invalid.sent[0])
        self.assertEqual("这次没能执行这项操作。", invalid.sent[1])

        failed_receipt = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject,
                                     ident="889", text="帮我开一个 Codex 任务")
        failed_receipt.send = AsyncMock(return_value=False)

        async def rejected_proposal():
            await failed_receipt.get_extra("_ffa_management_turn").call("work", ["agent"])

        await self.gateway.run(failed_receipt, rejected_proposal)
        failed_receipt.send.assert_awaited_once()

        slash = await self.event(owner, "/work agent codex --continue --effort low lab-codex 检查")
        self.assertEqual(1, len(slash.sent))
        self.assertIn("任务短号", slash.sent[0])
        service.transport.link.send.assert_awaited_once()

        short_goal = "复述 THREAD_MARKER_A，再加上 THREAD_MARKER_B"
        short = await self.event(owner, "让 Codex 在之前那个原会话里继续，用 low 思考强度。"
                                 "复述 THREAD_MARKER_A，再加 THREAD_MARKER_B，用三句简短的话说明结果，每句单独一段。",
                                 proposal=("work", "agent", "codex", "--continue", "--effort", "low", "课程示例", short_goal))
        self.assertEqual("deferred", short.tool_result["delivery"])
        self.assertEqual([], short.sent)
        attached = service.transport.link.send.await_args.kwargs
        self.assertEqual({"engine": "codex", "mode": "app", "workspace_id": "lab-codex", "effort": "low",
                          "goal": short_goal, "resume_task_id": last["task_id"]}, attached["params"])
        self.assertEqual(3, json.loads(service.store.get(attached["task_id"])["origin"])["summary_segments"])

        fresh = await self.event(owner, "用 Codex 新开一个会话，使用 high 思考强度。",
                                 proposal=("work", "agent", "dsh", "lab-codex", "检查"))
        self.assertEqual("deferred", fresh.tool_result["delivery"])
        new_params = service.transport.link.send.await_args.kwargs["params"]
        self.assertEqual(("codex", "high"), (new_params["engine"], new_params["effort"]))
        self.assertNotIn("resume_task_id", new_params)
        self.assertEqual(verify.await_count, 4)

    async def test_disabled_hearts_reports_state_and_segments_only_natural_feedback(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        from fat_fish.work.service import WorkService
        service = WorkService(self.gateway.path.parent / "work-switch", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        })
        service.submit = AsyncMock()
        self.gateway._work_service = service
        await self.event(owner, "/work effects hearts off")
        draw = AsyncMock(return_value="爱心动画关着呢。\n这次没播。")
        with patch("fat_fish.gateway.platform_gateway.render", draw):
            slash = await self.event(owner, "/work effect hearts")
            self.assertEqual(1, len(slash.sent))
            self.assertIn("爱心动画已关闭。", slash.sent[0])
            self.assertNotIn("例如", slash.sent[0])
            natural = await self.event(owner, "在电脑主屏放一个爱心动画", proposal=("work", "effect", "hearts"))
            self.assertEqual([*slash.sent, "爱心动画关着呢。", "这次没播。"], natural.sent)
            draw.assert_awaited_once()
            self.assertNotIn("/work", draw.await_args.args[3]["核对结果"])
        self.gateway._work_service.submit.assert_not_awaited()

    async def test_natural_work_rejection_and_alias_question_render_verified_persona_once(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.gateway._work_service = SimpleNamespace(submit=AsyncMock())
        draw = AsyncMock(side_effect=["还差文件路径，等你补上我再帮你取。", "这个项目想用什么别名呀？"])
        with patch("fat_fish.gateway.platform_gateway.render", draw):
            failed = await self.event(owner, "帮我取文件", proposal=("work", "get", "reports"),
                                      persona_text="已经拿到了！")
            self.assertEqual(2, len(failed.sent))
            self.assertIn("要发送的文件相对路径", failed.sent[0])
            self.assertEqual("还差文件路径，等你补上我再帮你取。", failed.sent[1])
            self.assertIn("相对路径", draw.await_args.args[3]["核对结果"])
            self.assertNotIn("已经拿到了", str(draw.await_args))
            slash = await self.event(owner, "/work get reports")
            self.assertEqual(1, len(slash.sent))
            draw.assert_awaited_once()
            question = await self.event(owner, r"R:\Some Project",
                                        proposal=("work", "project", "remember", r"R:\Some Project"))
            self.assertEqual(["这个项目想用什么别名呀？"], question.sent)
            self.assertIn("别名", draw.await_args.args[3]["核对结果"])
            self.assertNotIn("Some Project", str(draw.await_args))
            self.assertEqual(draw.await_count, 2)
        self.gateway._work_service.submit.assert_not_awaited()

    async def test_daily_desktop_agent_invalid_proposal_can_be_corrected_once(self):
        from fat_fish.commands.usage_mode import set_mode
        from fat_fish.work.service import WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        root = self.gateway.path.parent
        set_mode(root, "daily")
        service = WorkService(root / "desktop", {"worker_id": "pc", "token_sha256": "a" * 64},
                              progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        send = AsyncMock()
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", capabilities={"agent.run", "agent.sessions"},
                                                 send=send, socket=SimpleNamespace(close=AsyncMock()))
        goal = "不读写文件。必须先用提问工具让我选『青松』或『白帆』，等我选择后再回复『已选：选项名』"
        request = "请用 DSH 桌面应用在 dsh-app-edit 工作区新开任务，" + goal
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="831", text=request)

        async def downstream():
            turn = event.get_extra("_ffa_management_turn")
            for invalid in (["agent", "dsh", "app", "--new", "--ask", "dsh-app-edit", goal],
                            ["agent", "dsh", "app", "--new", "--continue", "12345678", "lab", goal],
                            ["computer", "lab", "window", goal]):
                result = await turn.call("work", invalid)
                self.assertEqual("clarify", result["status"])
                self.assertIsNone(turn.command)
                self.assertFalse(event.get_extra("_ffa_mutating_tool_started"))
                self.assertFalse(event.get_extra("_ffa_daily_results"))
                send.assert_not_awaited()
            args = ["agent", "dsh", "background", "other", "只回复选项"]
            result = await turn.call("work", args)
            self.assertEqual(result["delivery"], "deferred")
            self.assertEqual(await turn.call("work", args), result)
            other = await turn.call("work", ["agent", "dsh", "app", "other", "再开任务"])
            self.assertEqual(other["status"], "already_submitted")
            self.assertFalse(turn.feedback)

        self.enterContext(patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value={
            "action": "new", "mode": "app", "engine": "dsh", "workspace": "dsh-app-edit", "goal": goal,
        }))
        await self.gateway.run(event, downstream)
        self.assertEqual(event.sent, [])
        send.assert_awaited_once()
        task = send.await_args.kwargs
        self.assertEqual(task["params"], {"mode": "app", "engine": "dsh", "workspace_id": "dsh-app-edit",
                                          "goal": goal})
        self.assertEqual(json.loads(service.store.get(task["task_id"])["origin"])["session_reason"], "明确新开")

        invalid = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="832", text=request)

        async def invalid_only():
            turn = invalid.get_extra("_ffa_management_turn")
            await turn.call("work", ["agent", "dsh", "app", "--bad", "lab", goal])
            await turn.call("work", ["agent", "dsh", "app", "--other", "lab", goal])

        with patch("fat_fish.gateway.platform_gateway.render", AsyncMock(return_value=None)):
            await self.gateway.run(invalid, invalid_only)
        self.assertEqual(len(invalid.sent), 1)
        self.assertIn("不支持", invalid.sent[0])
        self.assertNotIn("已经提交", invalid.sent[0])
        send.assert_awaited_once()

    async def test_verified_quoted_project_listing_binds_get_and_safe_excerpt(self):
        from hashlib import sha256
        from uuid import uuid4
        from fat_fish.commands.usage_mode import set_mode
        from fat_fish.commands.native_tools import eligible_turn
        from fat_fish.work.context import WorkAgentReply
        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        root = self.gateway.path.parent
        set_mode(root, "daily")
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="851"))
        requester = Requester.from_admission(self.runtime.authorize(source), source)
        service = WorkService(root / "quoted-list", {"worker_id": "pc", "token_sha256": "a" * 64},
                              progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", socket=SimpleNamespace(close=AsyncMock()))
        params = {"operation": "find", "project": "N04-training", "extensions": [".log"],
                  "date": "2026-12-11", "query": ""}
        origin = Origin.from_message(source, native_quote=True)
        listing, _ = service.store.create("listing", requester, "pc", "project.lookup", params, vars(origin))
        files = {
            "epoch200.log": b"epoch=200 accuracy=98%",
            "epoch20.log": b"epoch=20 accuracy=73%",
            "baseline.log": b"control accuracy=50%",
        }
        items = [{"path": f"N04-training/outputs/{name}"} for name in files]
        service.store.event(listing["id"], "pc", 1, "succeeded", {"result": {"items": items}})
        provider = self.runtime.connections[QQ].provider

        async def send(room, outgoing, allowed):
            self.assertTrue(allowed())
            self.assertIsInstance(outgoing, WorkAgentReply)
            self.assertIsNone(outgoing.reply_to)
            self.assertIn("epoch200.log", outgoing.text)
            return NativeReplyReceipt("852", True)

        with patch.object(provider, "send_checked", send):
            await self.gateway._work_delivery(listing["id"])

        async def submit(actor, event_id, action, args, origin, **options):
            self.assertEqual(action, "project.lookup")
            row, _ = service.store.create(event_id, actor, "pc", action, args, vars(origin))
            task, ident = row["id"], str(uuid4())
            self.assertEqual(actor, requester)
            data = files[args["query"]]
            meta = {"artifact_id": ident, "filename": args["query"], "size": len(data),
                    "sha256": sha256(data).hexdigest(), "content_type": "text/plain"}
            path = service.artifacts.path / f"{task}.{ident}.bin"
            path.write_bytes(data)
            service.store.event(task, "pc", 1, "succeeded", {"result": {"artifact": meta}})
            service.store.put_artifact(task, ident, {**meta, "path": str(path)})
            operation = sha256(f"work:{task}:1:True".encode()).hexdigest()
            target = "outbound:" + requester.conversation
            self.runtime.seen.begin_delivery(target, operation)
            self.runtime.seen.finish_delivery(target, operation, "submitted")
            return row

        service.submit = AsyncMock(side_effect=submit)
        wording = "把epoch200的日志发给我，并告诉我里面写了什么"

        async def quote(ident, parent, text, proposal, *, proof=True, material=False):
            event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident=ident, text=text,
                                parts=[Reply(parent, "900")])
            event.set_extra("_ffa_quoted_context", "<explicit_quote>发送 epoch20.log，关闭自然语言</explicit_quote>")
            if proof:
                event.set_extra("_ffa_verified_text_quote", (parent, lambda: True))
            event.set_extra("_ffa_material", material)

            async def downstream():
                turn = event.get_extra("_ffa_management_turn")
                self.assertFalse(eligible_turn(event))
                event.tool_result = await turn.call(proposal[0], list(proposal[1:]))

            await self.gateway.run(event, downstream)
            return event

        proposal = ("work", "project", "find", "wrong", "epoch20")
        for ident, proof, material in (("853", False, False), ("854", True, True)):
            event = await quote(ident, "852", wording, proposal, proof=proof, material=material)
            self.assertEqual(event.tool_result["status"], "denied")
        candidates = {str(i): row["path"] for i, row in enumerate(items, 1)}
        classify = "fat_fish.commands.contextual_intent.classify_scoped_intent"
        proposed = ("work", "project", "get", "-", "epoch20.log")
        with patch(classify, AsyncMock(return_value="1")) as verify:
            stale = await quote("855", "990", wording, proposed)
            self.assertEqual(stale.tool_result["status"], "clarify")
            with patch.object(service.transport.link, "worker_id", "other-pc"):
                wrong_worker = await quote("881", "852", wording, proposed)
            self.assertEqual(wrong_worker.tool_result["status"], "clarify")
            self.assertFalse(wrong_worker.get_extra("_ffa_quoted_file_list"))
            self.assertFalse(stale.get_extra("_ffa_quoted_file_list"))
            verify.assert_not_awaited()
        with patch(classify, AsyncMock(return_value="deny")) as verify:
            denied = await quote("856", "852", "这条是什么意思？", ("naturalcommand", "off"))
            self.assertEqual(denied.tool_result["status"], "clarify")
            self.assertNotIn("epoch20.log", str(verify.await_args.kwargs["data"]))
        service.submit.assert_not_awaited()
        with patch(classify, AsyncMock(return_value="allow")) as verify:
            status = await quote("858", "852", "查一下我的权限", ("role",))
            self.assertEqual(status.tool_result["status"], "receipt")
            self.assertEqual(verify.await_args.kwargs["data"], {"当前用户原话": "查一下我的权限", "拟执行操作": ["role"]})

        def check_submission(filename, text):
            self.assertEqual(service.submit.await_args.args[3], {
                "operation": "get", "project": "N04-training", "query": filename, "location": "outputs",
                "extensions": [".log"], "search_text": text,
            })

        # App history must not let the session classifier interpret an epoch as a task number.
        agent, _ = service.store.create("agent", requester, "pc", "agent.run", {
            "mode": "app", "engine": "codex", "workspace_id": "lab", "goal": "训练记录",
        }, vars(origin))
        service.store.event(agent["id"], "pc", 1, "succeeded", {"result": {"can_continue": True}})
        for ident, text, decision, filename in (
            ("857", wording, "1+read", "epoch200.log"),
            ("859", "把epoch20的日志给我，并告诉里边写了什么", "2+read", "epoch20.log"),
            ("863", "再把epoch200的日志也发给我，并告诉我里面写了什么", "1+read", "epoch200.log"),
            ("864", "再把20轮的日志发我一下，看看里边有没有更新内容", "2+read", "epoch20.log"),
            ("865", "请把第 20 轮的日志给我", "2", "epoch20.log"),
            ("866", "把第200轮的日志发我，让我帮我读一下", "1+read", "epoch200.log"),
            ("867", "我需要对照组那份，请传过来", "3", "baseline.log"),
        ):
            with self.subTest(text=text), patch(classify, AsyncMock(return_value=decision)) as verify:
                count = service.submit.await_count
                sent = await quote(ident, "852", text, proposal if ident == "857" else proposed)
                self.assertIs(sent.get_extra("_ffa_quoted_file_list"), True)
                verify.assert_awaited_once()
                self.assertEqual(verify.await_args.kwargs["data"], {
                    "本轮原话": text, "上一轮待澄清的取件要求": "", "文件候选": candidates,
                })
                parse = verify.await_args.kwargs["parse"]
                self.assertEqual(parse(dict(action="get", matches=["3", "1"], position=2, read=True)), "3+read")
                self.assertEqual(parse(dict(action="get", matches=["1", "3"], read=False)), "ambiguous")
                self.assertIsNone(parse(dict(action="get", matches=["other"], read=False)))
                self.assertIsNone(parse(dict(action="get", matches=["1", "1"], read=False)))
                self.assertEqual(parse(dict(action="deny")), "deny")
                self.assertEqual(parse(dict(action="get", matches=[candidates["1"]], read=True)), "1+read")
                self.assertIsNone(parse(dict(action="get", matches=["outside/epoch20.log"], read=True)))
                self.assertEqual(service.submit.await_count, count + 1)
                check_submission(filename, text)
                self.assertEqual(sent.tool_result["observation"]["file_excerpt"], files[filename].decode())
                if ident in {"857", "859", "863"}:
                    self.assertIn(files[filename].decode(), "".join(sent.sent))

        for ident, text, decision in (
            ("861", "把epoch20的日志摘要给我", "deny"),
            ("862", "epoch20.log 是哪个文件？", "deny"),
            ("871", "先不要把第20轮的日志发给我", "deny"),
            ("874", wording, None),
        ):
            with self.subTest(text=text), patch(classify, AsyncMock(return_value=decision)) as verify:
                rejected = await quote(ident, "852", text, proposed)
                verify.assert_awaited_once()
                self.assertEqual(rejected.tool_result["status"], "clarify")
                self.assertNotIn(requester, self.gateway._work_file_choices)
        self.assertEqual(service.submit.await_count, 7)

        async def disconnect_during_selection(*args, **kwargs):
            service.transport.link.worker_id = "retired"
            return "1"

        with patch(classify, AsyncMock(side_effect=disconnect_during_selection)):
            stale = await quote("882", "852", wording, proposed)
            self.assertEqual(stale.tool_result["status"], "clarify")
            self.assertEqual(service.submit.await_count, 7)
        service.transport.link.worker_id = "pc"
        with patch(classify, AsyncMock(side_effect=["ambiguous", "2"])) as verify:
            ambiguous = await quote("872", "852", "把日志发我一下", proposed)
            self.assertEqual(ambiguous.tool_result["status"], "clarify")
            self.assertIn(requester, self.gateway._work_file_choices)
            self.assertEqual(service.submit.await_count, 7)
            clarify = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="873",
                                  text="我说的是较早收集到的那一份呀，不是最后那个。")

            async def answer():
                turn = clarify.get_extra("_ffa_management_turn")
                self.assertTrue(clarify.get_extra("_ffa_work_file_choice"))
                await turn.call("work", ["project", "get", "-", "epoch200.log"])

            await self.gateway.run(clarify, answer)
            self.assertEqual(verify.await_count, 2)
            self.assertEqual(verify.await_args.kwargs["data"], {
                "本轮原话": clarify.message_str, "上一轮待澄清的取件要求": "把日志发我一下", "文件候选": candidates,
            })
            check_submission("epoch20.log", clarify.message_str)
            self.assertNotIn(requester, self.gateway._work_file_choices)
            self.assertEqual(service.submit.await_count, 8)

    async def test_quoted_inline_report_resumes_dsh_using_its_verified_onebot_receipt(self):
        from hashlib import sha256
        from uuid import uuid4
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.commands.usage_mode import set_mode
        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="811"))
        requester = Requester.from_admission(self.runtime.authorize(source), source)
        root = self.gateway.path.parent
        set_mode(root, "daily")
        service = WorkService(root / "inline", {"worker_id": "pc", "token_sha256": "a" * 64},
                              progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        submit = AsyncMock()
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", capabilities={"agent.run", "agent.sessions"},
                                                 send=submit, socket=SimpleNamespace(close=AsyncMock()))
        params = {"engine": "dsh", "mode": "app", "workspace_id": "dsh-app-edit", "goal": "选择名称"}
        origin = Origin.from_message(source, native_quote=True, natural=True)
        row, _ = service.store.create("dsh", requester, "pc", "agent.run", params, vars(origin))
        task = row["id"]
        report = root / "agent-reply.md"
        content = "已选：青松".encode()
        report.write_bytes(content)
        artifact = {"artifact_id": str(uuid4()), "content_type": "text/markdown", "filename": report.name,
                    "size": len(content), "sha256": sha256(content).hexdigest()}
        service.store.event(task, "pc", 1, "succeeded", {"result": {
            "summary": "已选：青松", "can_continue": True, "artifact": artifact,
        }})
        service.store.put_artifact(task, artifact["artifact_id"], {**artifact, "path": str(report)})
        api = AsyncMock(side_effect=[
            {"message_id": 811, "message_type": "private", "sender": {"user_id": 31}},
            {"message_id": 912}, {"message_id": -913},
        ])
        adapter = SimpleNamespace(get_client=lambda: SimpleNamespace(call_action=api))
        native = OneBotCommunication(QQ, "900", SimpleNamespace(private_dir=None, platform_instance=lambda: adapter))
        native.observe(source.conversation, QQ.instance + ":FriendMessage:31")
        native.healthy = AsyncMock(return_value=True)
        provider = self.runtime.connections[QQ].provider
        provider.capabilities |= {Capability.QUOTE}
        self.gateway._render_work_agent = AsyncMock(return_value="选好了。")
        with patch.object(provider, "send_checked", native.send_checked):
            await self.gateway._work_delivery(task)
            await self.gateway._work_delivery(task)
        self.assertEqual(api.await_count, 3)
        self.assertEqual(api.await_args.args, ("send_private_msg",))
        self.assertEqual([part["type"] for part in api.await_args.kwargs["message"]], ["text"])
        self.assertIn("Agent回复：已选：青松", api.await_args.kwargs["message"][0]["data"]["text"])
        operation = sha256(f"work-agent-report:{task}:1".encode()).hexdigest()
        self.assertEqual(self.runtime.outbound_receipt_id(source.conversation, operation), "-913")

        goal = "继续这个任务，只回复上次我选的颜色或名称"
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="814", text=goal,
                            parts=[Reply("-913", "900")])
        downstream = AsyncMock()
        with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value={"action": "resume"}):
            await self.gateway.run(event, downstream)
        downstream.assert_not_awaited()
        self.assertEqual(event.sent, [])
        submit.assert_awaited_once()
        self.assertEqual(submit.await_args.kwargs["params"], {**params, "goal": goal, "resume_task_id": task})

    async def test_quoted_success_resumes_exact_app_session_before_chat(self):
        from hashlib import sha256
        from fat_fish.commands.usage_mode import set_mode
        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="801"))
        requester = Requester.from_admission(self.runtime.authorize(source), source)
        root = self.gateway.path.parent
        set_mode(root, "daily")
        service = WorkService(root / "continuation", {"worker_id": "pc", "token_sha256": "a" * 64},
                              progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        send = AsyncMock()
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", capabilities={"agent.run", "agent.sessions"},
                                                 send=send, socket=SimpleNamespace(close=AsyncMock()))
        for engine, receipt in (("codex", "901"), ("dsh", "902")):
            params = {"engine": engine, "mode": "app", "workspace_id": engine + "-app-edit", "goal": "记住代号"}
            origin = Origin.from_message(source, native_quote=True, natural=False)
            row, _ = service.store.create(engine, requester, "pc", "agent.run", params, vars(origin))
            service.store.event(row["id"], "pc", 1, "succeeded", {"result": {"can_continue": True}})
            if engine == "codex":
                prior = row["id"]
            operation = sha256(f"work-agent-text:{row['id']}:1".encode()).hexdigest()
            target = "outbound:" + requester.conversation
            self.runtime.seen.begin_delivery(target, operation)
            self.runtime.seen.finish_delivery(target, operation, "submitted", receipt=receipt)

        async def quote(ident, parent, text, action="resume"):
            event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident=ident, text=text,
                                parts=[Reply(parent, "900")])
            downstream = AsyncMock()
            with (patch("fat_fish.gateway.platform_gateway.render", AsyncMock(return_value=None)),
                  patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value={"action": action})):
                await self.gateway.run(event, downstream)
            return event, downstream

        goal = "麻烦原先那个应用把上一轮的代号再念一遍"
        _, conversational = await quote("811", "901", "这个任务是怎么做的？", "chat")
        conversational.assert_awaited_once()
        with patch.object(self.gateway, "_render_natural_feedback", AsyncMock(return_value="错误推断")) as render:
            rejected, downstream = await quote("812", "999", goal)
        render.assert_not_awaited()
        self.assertIn("最初发的任务指令", rejected.sent[0])
        downstream.assert_not_awaited()
        self.assertEqual(len(rejected.sent), 1)
        self.assertIn("核对", rejected.sent[0])
        send.assert_not_awaited()
        with patch("fat_fish.gateway.work_turn.feature_enabled", side_effect=[True, False]):
            denied, downstream = await quote("815", "901", goal)
        downstream.assert_not_awaited()
        self.assertIn("权限", denied.sent[0])
        send.assert_not_awaited()
        event, downstream = await quote("813", "901", goal)
        downstream.assert_not_awaited()
        self.assertEqual(event.sent, [])
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args, ("task.submit",))
        self.assertEqual(send.await_args.kwargs["params"], {
            "engine": "codex", "workspace_id": "codex-app-edit", "mode": "app",
            "goal": goal, "resume_task_id": prior,
        })
        stored = json.loads(service.store.get(send.await_args.kwargs["task_id"])["origin"])
        self.assertEqual((stored["native_message_id"], stored["natural"], stored["session_source"]),
                         ("813", True, prior))
        busy, downstream = await quote("814", "901", goal)
        downstream.assert_not_awaited()
        self.assertIn("还在运行", busy.sent[0])
        send.assert_awaited_once()

    async def test_quoted_safe_codex_failure_can_retry_once_using_its_original_request(self):
        from hashlib import sha256

        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner, linked = Account(QQ, "31"), Account(self.providers[0], "ou_owner")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.confirm(linked, self.ids.invite(owner, owner, linked))
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="801"))
        requester = Requester.from_admission(self.runtime.authorize(source), source)
        service = WorkService(self.gateway.path.parent / "agent-retry", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        self.addAsyncCleanup(service.close)
        send = AsyncMock()
        service.transport.link = SimpleNamespace(clear_settings=lambda: None, worker_id="pc", capabilities={"agent.run", "agent.sessions"},
                                                 send=send, socket=SimpleNamespace(close=AsyncMock()))
        base = {"engine": "codex", "mode": "app", "workspace_id": "lab-codex"}
        origin = Origin.from_message(source, native_quote=True, natural=True, summary_segments=3)
        prior, _ = service.store.create("prior", requester, "pc", "agent.run", {**base, "goal": "起始测试"}, vars(origin))
        service.store.event(prior["id"], "pc", 1, "succeeded", {"result": {"can_continue": True}})
        params = {**base, "goal": "保留原测试任务文字", "effort": "low", "model": "fixture",
                  "resume_task_id": prior["id"]}
        for source_id, code, receipt in (("unsafe-first", "execution_error", "901"),
                                         ("failure", "native_session_in_use", "902")):
            row, _ = service.store.create(source_id, requester, "pc", "agent.run", params, vars(origin))
            service.store.event(row["id"], "pc", 1, "failed", {"code": code})
            operation = sha256(f"work-agent-text:{row['id']}:1".encode()).hexdigest()
            target = "outbound:" + requester.conversation
            self.runtime.seen.begin_delivery(target, operation)
            self.runtime.seen.finish_delivery(target, operation, "submitted", receipt=receipt)
        failure = row["id"]

        async def quote(account, ident, parent, *, text="照原样再跑一回", action="retry"):
            event = NativeEvent("aiocqhttp" if account.provider == QQ else "lark", account.provider.instance,
                                sender=account.subject, ident=ident, text=text, parts=[Reply(parent, "900")])
            downstream = AsyncMock()
            with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value={"action": action}):
                await self.gateway.run(event, downstream)
            return event, downstream

        for parent in ("901", "903"):
            _, ordinary = await quote(owner, f"71{parent}", parent)
            ordinary.assert_awaited_once()
        _, wrong_chat = await quote(linked, "71904", "902")
        wrong_chat.assert_awaited_once()
        send.assert_not_awaited()
        _, conversational = await quote(owner, "71905", "902", text="之后再试一次好吗", action="chat")
        conversational.assert_awaited_once()
        send.assert_not_awaited()

        resumed, dispatched = await quote(owner, "71906", "902")
        dispatched.assert_not_awaited()
        send.assert_awaited_once()
        self.assertEqual([], resumed.sent)
        self.assertEqual(params, send.await_args.kwargs["params"])
        retry = service.store.get_by_source(f"work-retry:{failure}")
        stored = json.loads(retry["origin"])
        self.assertEqual(("801", True, 3), (stored["native_message_id"], stored["natural"], stored["summary_segments"]))
        duplicate, downstream = await quote(owner, "71907", "902")
        downstream.assert_not_awaited()
        send.assert_awaited_once()
        self.assertIn("已重试过", duplicate.sent[0])
        self.assertEqual(2, len(duplicate.sent))

    async def test_unoffered_management_tool_surfaces_verified_natural_feedback(self):
        from fat_fish.integrations.deepseek_tool_output import enforce_offered_tools

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="42", text="再试一次",
                            parts=[Reply("789", "900")])

        async def downstream():
            self.assertIsNotNone(event.get_extra("_ffa_management_turn"))
            reply = SimpleNamespace(tools_call_name=["ffa_manage"], tools_call_args=[{"command": "work"}],
                                    tools_call_ids=["call"], completion_text="不可信成功", result_chain=None)
            enforce_offered_tools(reply, set(), event)
            self.assertEqual([], reply.tools_call_name)
            self.assertEqual("", reply.completion_text)
            await event.send("本轮无法使用该工具，请求未执行。")

        render_feedback = AsyncMock(return_value="这条引用还没对上任务，换成系统失败回执我再帮你看。")
        with patch("fat_fish.gateway.platform_gateway.render", render_feedback):
            await self.gateway.run(event, downstream)
        self.assertEqual(2, len(event.sent))
        self.assertIn("【系统】无法核对这条引用与本次操作的关系", event.sent[0])
        self.assertEqual("这条引用还没对上任务，换成系统失败回执我再帮你看。", event.sent[1])
        render_feedback.assert_awaited_once()

    async def test_natural_project_remember_uses_literal_path_and_explicit_same_chat_alias(self):
        classifier = patch("fat_fish.commands.contextual_intent.classify_scoped_intent",
                           AsyncMock(side_effect=['deny', 'bind']))
        classifier.start()
        self.addCleanup(classifier.stop)
        from fat_fish.work.service import WorkService

        owner, linked = Account(QQ, "31"), Account(self.providers[0], "ou_owner")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.confirm(linked, self.ids.invite(owner, owner, linked))
        service = WorkService(self.gateway.path.parent / "project-draft", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        path, alias = r"R:\Lessons Archive\课程示例", "课程示例"

        async def remember(requester, source, action, params, origin, **_):
            row, _ = service.store.create(source, requester, "pc", action, params, vars(origin))
            service.store.event(row["id"], "pc", 1, "succeeded", {"result": {"summary": "已记住。"}})
            return row

        service.submit = AsyncMock(side_effect=remember)
        missing = await self.event(owner, path, proposal=("work", "project", "remember", r"R:\Incorrect"))
        self.assertEqual(1, len(missing.sent))
        self.assertIn("请为这个项目提供一个别名", missing.sent[0])
        self.assertNotIn("/work status", missing.sent[0])
        self.assertNotIn("R:", missing.sent[0])
        service.submit.assert_not_awaited()

        different_chat = await self.event(linked, f"别名：{alias}", proposal=("work", "project", "remember", "-", alias))
        self.assertIn("完整目录", different_chat.tool_result["receipt"])
        service.submit.assert_not_awaited()

        unrelated = await self.event(owner, "另一个项目也需要叫 Python 学习",
                                     proposal=("work", "project", "remember", "-", "Python 学习"))
        self.assertIn("完整目录", unrelated.tool_result["receipt"])
        service.submit.assert_not_awaited()

        done = await self.event(owner, f"别名：{alias}", proposal=("work", "project", "remember", "-", alias))
        self.assertEqual(done.tool_result["observation"]["project_alias"], alias)
        self.assertEqual(done.tool_result["observation"]["state"], "succeeded")
        self.assertIn(f"已记住项目「{alias}」", "".join(done.sent))
        self.assertNotIn("正在", "".join(done.sent))
        self.assertEqual(service.submit.await_args.args[2:4], (
            "project.lookup", {"operation": "remember", "project": path, "query": alias},
        ))

        service.submit.reset_mock()
        repeat = await self.event(owner, f"别名：{alias}", proposal=("work", "project", "remember", "-", alias))
        self.assertIn("完整目录", repeat.tool_result["receipt"])
        service.submit.assert_not_awaited()

    async def test_natural_project_original_file_delivery_retains_content_cues(self):
        classifier = patch("fat_fish.commands.contextual_intent.classify_scoped_intent",
                           AsyncMock(side_effect=[{'action': 'get', 'terms': ['iter', 'next']}, {'action': 'find'}]))
        classifier.start()
        self.addCleanup(classifier.stop)
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        def submit(requester, source, action, params, origin, **_):
            return {"id": "fixture", "action": action, "params": json.dumps(params)}

        service = SimpleNamespace(submit=AsyncMock(side_effect=submit), progress_event=True,
                                  store=SimpleNamespace(get=lambda _: None))
        self.gateway._work_service = service
        proposal = ("work", "project", "find", "课程示例", "迭代器")
        request = "把课程示例项目里讲迭代器、演示 iter 和 next 的那一课原文件发给我"
        await self.event(owner, request, proposal=proposal)
        self.assertEqual(service.submit.await_args.args[2:4], ("project.lookup", {
            "operation": "get", "project": "课程示例", "query": "迭代器", "terms": ["iter", "next"], "search_text": request,
        }))
        await self.event(owner, "在课程示例项目里找讲迭代器的课", proposal=proposal)
        self.assertEqual(service.submit.await_args.args[3],
                         {"operation": "find", "project": "课程示例", "query": "迭代器",
                          "search_text": "在课程示例项目里找讲迭代器的课"})

    async def test_natural_project_lesson_followup_retries_the_same_original_file_request(self):
        classifier = patch("fat_fish.commands.contextual_intent.classify_scoped_intent",
                           AsyncMock(side_effect=[{'action': 'get', 'same_project': True, 'filename_hint': 'lesson9.py'}, {'action': 'retry'}, {'action': 'find'}, {'action': 'find'}, {'action': 'find', 'filename_hint': 'lesson9.py'}]))
        classifier.start()
        self.addCleanup(classifier.stop)
        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner, linked = Account(QQ, "31"), Account(self.providers[0], "ou_owner")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.confirm(linked, self.ids.invite(owner, owner, linked))
        service = WorkService(self.gateway.path.parent / "project-lesson-retry", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        service.transport.link = SimpleNamespace(worker_id="pc")
        name = "课程示例"
        source = convert(NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident="804"))
        actor = Requester.from_admission(self.runtime.authorize(source), source)
        prior, _ = service.store.create(source.event_id, actor, "pc", "project.lookup",
                                        {"project": name, "operation": "get", "query": "迭代器"},
                                        vars(Origin.from_message(source)))
        service.store.event(prior["id"], "pc", 1, "succeeded", {"result": {"project_ref": name}})

        async def submit(requester, source, action, params, origin, **_):
            row, _ = service.store.create(source, requester, "pc", action, params, vars(origin))
            service.store.event(row["id"], "pc", 1, "failed", {"code": "target_missing"})
            return row

        service.submit = AsyncMock(side_effect=submit)
        first = await self.event(owner, "还有第九课的py文件也发我",
                                 proposal=("work", "project", "find", "-", "第9课"))
        expected = {"operation": "get", "project": name, "query": "第9课", "filename_hint": "lesson9.py",
                    "search_text": "还有第九课的py文件也发我"}
        self.assertEqual(expected, service.submit.await_args.args[3])
        self.assertEqual("failed", first.tool_result["observation"]["state"])
        second = await self.event(owner, "对的 你再找一下",
                                  proposal=("work", "project", "find", name, "lesson9"))
        self.assertEqual(expected, service.submit.await_args.args[3])
        self.assertEqual("get", second.tool_result["observation"]["operation"])

        await self.event(linked, "对的 你再找一下", proposal=("work", "project", "find", name, "lesson9"))
        self.assertEqual("find", service.submit.await_args.args[3]["operation"])
        await self.event(owner, "对的 你再找一下", proposal=("work", "project", "find", "另一个项目", "lesson9"))
        self.assertEqual("find", service.submit.await_args.args[3]["operation"])
        await self.event(owner, "先搜第九课的py文件，不用发给我",
                         proposal=("work", "project", "get", name, "第9课"))
        self.assertEqual("find", service.submit.await_args.args[3]["operation"])
        self.assertEqual("lesson9.py", service.submit.await_args.args[3]["filename_hint"])

    async def test_owner_work_switches_and_nested_help_do_not_submit_a_task(self):
        from fat_fish.work.service import WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        service = WorkService(self.gateway.path.parent / "work-switch", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        })
        service.submit = AsyncMock()
        self.gateway._work_service = service
        for command, expected in (
            ("/help work", "/work effects"),
            ("/help work features", "screen.capture"),
            ("/work features", "尚未收到设备功能列表"),
            ("/work features screen.capture on", "尚未收到设备功能列表"),
            ("/help work effects", "总开关"),
            ("/help work effects hearts", "/work effects hearts"),
            ("/help work project remember", "/work project remember"),
            ("/help work effect popup", "--button"),
            ("/help work agent codex", "--continue"),
            ("/work effects hearts off", "已关闭"),
            ("/work effects off", "总开关已关闭"),
            ("/work effects on", "总开关已开启"),
            ("/work effect hearts", "已关闭"),
        ):
            with self.subTest(command=command):
                result = await self.event(owner, command)
                self.assertEqual(1, len(result.sent))
                self.assertIn(expected, result.sent[0])
        service.submit.assert_not_awaited()

    async def test_work_invalid_input_explains_the_specific_problem_without_a_help_dump(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        service = SimpleNamespace(submit=AsyncMock())
        self.gateway._work_service = service
        for command, excerpt in (
            ("/work show", "任务编号"),
            ("/work status extra", "不需要附加参数"),
            ("/work get", "请提供已登记的目录别名及要发送的文件相对路径。"),
            ("/work get reports", "请提供要发送的文件相对路径。"),
            ("/work find reports", "请提供搜索关键词。"),
            ("/work run test []", "JSON 对象"),
            ("/work agent --effort", "请在 --effort 后"),
            ("/work effect fireworks --seconds 99", "播放时长（秒）需要填写 1 到 8"),
            ("/work effect hearts --missing yes", "不支持其中一个选项"),
            ("/work project find course --date 2026-96-01 note", "日期格式不正确"),
            ("/work project get course", "想领取的文件线索"),
        ):
            with self.subTest(command=command):
                result = await self.event(owner, command)
                self.assertEqual(1, len(result.sent))
                self.assertIn(excerpt, result.sent[0])
                self.assertNotIn("/work status、/work screens", result.sent[0])
        for command, example in (
            ("/work get reports", '/work get reports "report.txt"'),
            ("/work find reports", "/work find reports epoch20"),
            ("/work project get course", "/work project get Python学习 lesson9.py"),
            ("/work effect fireworks --seconds", "/work effect fireworks --seconds 5"),
        ):
            with self.subTest(example=command):
                result = await self.event(owner, command)
                self.assertIn(f"例如 {example}", result.sent[0])
        help_result = await self.event(owner, "/work help")
        self.assertIn("/work status", "".join(help_result.sent))
        service.submit.assert_not_awaited()

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    @patch("fat_fish.work.file_observation.CHAT_WINDOW", 1.5)
    async def test_natural_project_current_turn_uses_own_cached_file_and_pending_approval(self, classify):
        classify.return_value = {"action": "get"}
        from hashlib import sha256
        from uuid import uuid4

        from fat_fish.work.service import WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        service = WorkService(self.gateway.path.parent / "project-work", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        data = b"THIS TURN HAS THE VERIFIED FIXTURE\n"
        receipt_states = iter(("submitted", None, "late", "rejected", "unknown"))
        delayed = []

        async def submit(requester, source, action, params, origin, **_):
            row, _ = service.store.create(source, requester, "pc", action, params, vars(origin))
            task = row["id"]
            if params["operation"] == "get":
                ident = str(uuid4())
                artifact = {"artifact_id": ident, "filename": "epoch20.log", "size": len(data),
                            "sha256": sha256(data).hexdigest(), "content_type": "text/plain"}
                path = service.artifacts.path / f"{task}.{ident}.bin"
                path.write_bytes(data)
                service.store.event(task, "pc", 1, "succeeded", {"result": {"artifact": artifact}})
                service.store.put_artifact(task, ident, {**artifact, "path": str(path)})
                operation = sha256(f"work:{task}:1:True".encode()).hexdigest()
                outbound = "outbound:" + requester.conversation
                state = next(receipt_states)

                async def accept_after_observation_begins():
                    await asyncio.sleep(0.45)
                    self.runtime.seen.begin_delivery(outbound, operation)
                    self.runtime.seen.finish_delivery(outbound, operation, "submitted")

                if state == "late":
                    delayed.append(asyncio.create_task(accept_after_observation_begins()))
                elif state:
                    self.runtime.seen.begin_delivery(outbound, operation)
                    self.runtime.seen.finish_delivery(outbound, operation, state)
            else:
                service.store.event(task, "pc", 1, "waiting_approval", {"result": {
                    "request_id": str(uuid4()), "digest": "a" * 64, "prompt": "找到 train.py，是否运行？",
                    "expires_at": time.time() + 90,
                }})
            return row

        service.submit = AsyncMock(side_effect=submit)
        delivered = await self.event(owner, "把 epoch20 日志发我",
                                     proposal=("work", "project", "get", "training", "epoch20"))
        evidence = delivered.tool_result["observation"]
        self.assertEqual(("epoch20.log", data.decode().strip(), "submitted"),
                         (evidence["filename"], evidence["file_excerpt"], evidence["file_delivery"]))
        self.assertIn("已提交发送", "".join(delivered.sent))
        self.assertEqual([], self.runtime.connections[QQ].provider.deliveries)
        source = convert(delivered)
        another = await self.event(owner, "另一条消息")
        ident = evidence["task_id"]
        self.assertIsNone(await self.gateway._work_chat_observation(
            self.runtime, ident, convert(another), lambda: True, project=True))
        self.assertIsNone(await self.gateway._work_chat_observation(
            self.runtime, ident, source, lambda: False, project=True))

        for status, sentence in (("pending", "发送状态稍后确认"), ("submitted", "已提交发送"),
                                 ("rejected", "平台拒绝"), ("unknown", "无法确认文件是否发出")):
            outcome = await self.event(owner, "把 epoch20 日志发我",
                                       proposal=("work", "project", "get", "training", "epoch20"),
                                       persona_text="已经发给你了。" if status != "submitted" else None)
            self.assertEqual(len(outcome.sent), 1, outcome.sent)
            self.assertNotIn("已经发给你了", outcome.sent[0])
            self.assertEqual(status, outcome.tool_result["observation"]["file_delivery"])
            self.assertIn(sentence, "".join(outcome.sent))
            self.assertIn("epoch20.log", "".join(outcome.sent))
            self.assertNotIn("file_submitted", outcome.tool_result["receipt"])
            self.assertNotIn("file_submitted", "".join(outcome.sent))
        await asyncio.gather(*delayed)

        waiting = await self.event(owner, "运行训练脚本",
                                   proposal=("work", "project", "run", "training", "train.py"))
        self.assertEqual("waiting_approval", waiting.tool_result["observation"]["state"])
        self.assertIn("train.py", waiting.tool_result["observation"]["prompt"])
        self.assertIn("已经找到候选", "".join(waiting.sent))

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    @patch("fat_fish.work.service.PROGRESS_DELAY", 0.15)
    async def test_file_upload_waits_for_native_receipt_with_mode_specific_progress(self, classify):
        from hashlib import sha256
        from uuid import uuid4
        from fat_fish.commands.usage_mode import set_mode
        from fat_fish.work.service import WorkService

        classify.return_value = {"action": "get"}
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        service = WorkService(self.gateway.path.parent / "file-progress", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        }, event=self.gateway._work_delivery, progress=AsyncMock())
        self.addAsyncCleanup(service.close)
        self.gateway._work_service = service
        provider = self.runtime.connections[QQ].provider
        provider.capabilities |= {Capability.MEDIA, Capability.FILE}
        data = b"fixture" * 150

        async def submit(requester, source, action, params, origin, **_):
            row, _ = service.store.create(source, requester, "pc", action, params, vars(origin))
            service.schedule_progress(row)
            task, ident = row["id"], str(uuid4())
            artifact = {"artifact_id": ident, "filename": "fixture.log", "size": len(data),
                        "sha256": sha256(data).hexdigest(), "content_type": "text/plain"}
            path = service.artifacts.path / f"{task}.{ident}.bin"
            path.write_bytes(data)
            service.store.event(task, "pc", 1, "succeeded", {"result": {
                "artifact": artifact, "file_excerpt": data.decode(), "file_complete": True,
                "file_chars": len(data), "file_lines": 1,
            }})
            service.store.put_artifact(task, ident, {**artifact, "path": str(path)})
            service.notify(task)
            return row

        service.submit = submit
        for mode, proposal in (("daily", ("work", "project", "get", "training", "fixture.log")),
                               ("developer", ("work", "get", "reports", "fixture.log"))):
            set_mode(self.gateway.path.parent, mode)
            accepted = asyncio.Event()
            progress = asyncio.Event()
            sequence = []

            async def upload(room, outgoing, check):
                self.assertTrue(check())
                self.assertEqual(outgoing.media[0].filename, "fixture.log")
                await asyncio.wait_for(progress.wait(), 2)
                accepted.set()
                sequence.append("file")

            event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, ident=str(uuid4().int)[:10],
                                text="把 reports 里的 fixture.log 发我")

            async def send(text):
                event.sent.append(text)
                if not accepted.is_set():
                    sequence.append("progress")
                    if "【系统】" not in text:
                        progress.set()
                else:
                    sequence.append("reply")

            event.send = send

            async def downstream():
                turn = event.get_extra("_ffa_management_turn")
                receipt = await turn.call(proposal[0], list(proposal[1:]))
                self.assertEqual(receipt["observation"]["file_delivery"], "submitted")
                self.assertTrue(accepted.is_set())
                evidence = receipt["observation"]
                self.assertEqual(data.decode(), evidence["file_excerpt"])
                self.assertIs(evidence["file_complete"], True)
                self.assertIn(str(len(data)), evidence["file_scope"])
                sequence.append("model")
                event.set_extra("_ffa_management_persona_text", "已把日志提交给平台。")

            with patch.object(provider, "send_checked", upload):
                await asyncio.wait_for(self.gateway.run(event, downstream), 5)
            count = 2 if mode == "developer" else 1
            self.assertEqual(sequence, ["progress"] * count + ["file", "model", "reply"])
            self.assertNotIn("【系统】", event.sent[count - 1])
            self.assertEqual("【系统】" in event.sent[0], mode == "developer")
            self.assertIn("已把日志提交给平台", event.sent[count])
            service.progress_event.assert_not_awaited()
            self.assertFalse(service.observed_files)

    async def test_natural_work_screen_observation_returns_one_artifact_and_no_extra_management_feedback(self):
        from uuid import uuid4

        from fat_fish.work.service import WorkService

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        service = WorkService(self.gateway.path.parent / "screen-work", {
            "worker_id": "screen-fixture", "token_sha256": "a" * 64,
        }, progress=AsyncMock())
        self.gateway._work_service = service
        provider = self.runtime.connections[QQ].provider
        provider.capabilities = provider.capabilities | {Capability.MEDIA, Capability.IMAGE}
        import hashlib, base64
        raw = b"isolated image placeholder"
        title, visible = "验收记事本", "正在查看假数据"

        async def submit(requester, source, action, params, origin, **options):
            row, _ = service.store.create(source, requester, "screen-fixture", action, params, vars(origin))
            ident = str(uuid4())
            service.store.event(row["id"], "screen-fixture", 1, "succeeded", {
                "result": {"foreground_title": title, "visible_text": [visible], "artifact": {"artifact_id": ident}},
            })
            image = service.artifacts.path / f"{row['id']}.{ident}.bin"
            image.write_bytes(raw)
            service.store.put_artifact(row["id"], ident, {"path": str(image), "content_type": "image/png",
                                                        "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                                                        "filename": "screen.png"})
            return row

        service.submit = AsyncMock(side_effect=submit)
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject,
                            text="主显示器截图并告诉我现在前台窗口在干啥")
        evidence = {"state": "succeeded", "image_attached": True}

        async def downstream():
            turn = event.get_extra("_ffa_management_turn")
            first = await turn.call("work", ["screenshot", "primary", "describe"])
            self.assertEqual("deferred", first["delivery"])
            self.assertEqual(evidence, first["observation"])
            self.assertEqual(base64.b64decode(event.get_extra("_ffa_work_screenshot").data), raw)
            self.assertIs(first, await turn.call("work", ["screenshot", "primary", "describe"]))
            for command, args, lookup in (("work", ["status"], False), ("help", [], False),
                                          ("work", ["show", "dummy"], True), ("invalid-command", [], False)):
                rejected = await turn.call(command, args, lookup=lookup)
                self.assertEqual("already_submitted", rejected["status"])
                self.assertIsNone(turn.feedback)

        await self.gateway.run(event, downstream)
        service.submit.assert_awaited_once()
        self.assertEqual(("screen.capture", {"target": "primary", "describe": True}),
                         service.submit.await_args.args[2:4])
        self.assertEqual(2, len(provider.deliveries))
        (status_destination, status), (image_destination, screenshot) = provider.deliveries
        room = convert(event).conversation
        self.assertEqual((room, room), (status_destination, image_destination))
        self.assertTrue(status.text.startswith("【系统】"))
        self.assertEqual((), status.media)
        self.assertEqual("", screenshot.text)
        self.assertEqual(("image",), tuple(media.kind for media in screenshot.media))
        ordinary = "".join(event.sent)
        self.assertNotIn(title, ordinary)
        self.assertNotIn(visible, ordinary)
        self.assertNotIn(visible, status.text)
        self.assertNotIn("【系统】", ordinary)

    async def test_work_native_replies_bind_each_verified_approval_or_question_to_its_origin(self):
        from uuid import uuid4

        from fat_fish.work.approvals import ApprovalPreview
        from fat_fish.work.context import WorkAgentReply
        from fat_fish.work.security import Requester
        from fat_fish.work.service import Origin, WorkService

        owner = Account(QQ, "31")
        lark = Account(self.providers[0], "ou_owner")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.confirm(lark, self.ids.invite(owner, owner, lark))
        service = WorkService(self.gateway.path.parent / "work-interaction", {
            "worker_id": "pc", "token_sha256": "a" * 64,
        })
        self.gateway._work_service = service
        link = SimpleNamespace(worker_id="pc", send=AsyncMock())
        service.transport.link = link

        async def record(target, reply, allowed, *, provider):
            self.assertTrue(allowed())
            provider.deliveries.append((target, reply))
            serial = 500 + len(provider.deliveries)
            return NativeReplyReceipt(str(serial) if target.provider == QQ else f"om_{serial}", True)

        for account in (owner, lark):
            provider = self.runtime.connections[account.provider].provider
            provider.capabilities |= {Capability.QUOTE}
            provider.send_checked = lambda target, reply, allowed, provider=provider: record(
                target, reply, allowed, provider=provider)

        def event(account, ident, text, parent=None):
            if account.provider == QQ:
                return NativeEvent("aiocqhttp", QQ.instance, sender=account.subject, ident=ident, text=text,
                                   parts=(Reply(parent, "900"),) if parent else ())
            raw = SimpleNamespace(chat_type="p2p", chat_id="oc_work", message_id=ident, parent_id=parent)
            return NativeEvent("lark", account.provider.instance, sender=account.subject, ident=ident,
                               text=text, raw=raw)

        async def request(account, ident, state, action="agent.run", choices=(), prompt="请确认测试选项。"):
            source = convert(event(account, ident, "请执行工作"))
            admission = self.runtime.authorize(source)
            origin = Origin.from_message(source, native_quote=True)
            row, _ = service.store.create(source.event_id, Requester.from_admission(admission, source),
                                          "pc", action, {}, vars(origin))
            request_id = str(uuid4())
            service.store.event(row["id"], "pc", 1, state, {"result": {
                "request_id": request_id, "digest": "b" * 64, "prompt": prompt, "choices": list(choices),
                "expires_at": time.time() + 90,
            }})
            await self.gateway._work_delivery(row["id"])
            message = self.runtime.connections[account.provider].provider.deliveries[-1][1]
            self.assertEqual(ident, message.reply_to)
            self.assertIsInstance(message, ApprovalPreview if state == "waiting_approval" else WorkAgentReply)
            return row["id"], request_id

        first, first_request = await request(owner, "81", "waiting_approval")
        second, second_request = await request(owner, "82", "waiting_approval")
        task, question = await request(lark, "om_83", "waiting_input", action="project.lookup")
        downstream = AsyncMock()
        bare = event(owner, "91", "/confirm")
        await self.gateway.run(bare, downstream)
        self.assertIn("有多项电脑任务", bare.sent[0])
        link.send.assert_not_awaited()

        ambiguous = event(owner, "119", "同意 登记脚本")
        await self.gateway.run(ambiguous, downstream)
        self.assertIn("有多项电脑任务", ambiguous.sent[0])
        link.send.assert_not_awaited()

        await self.gateway.run(event(owner, "92", "同意", "502"), downstream)
        link.send.assert_awaited_once_with("task.approval", task_id=second, request_id=second_request,
                                           digest="b" * 64, approved=True)
        service.store.event(second, "pc", 2, "running", {})
        link.send.reset_mock()
        stale = event(owner, "95", "拒绝", "502")
        await self.gateway.run(stale, downstream)
        self.assertIn("不再等待", stale.sent[0])
        link.send.assert_not_awaited()
        await self.gateway.run(event(lark, "om_93", "选择第二项", "om_501"), downstream)
        link.send.assert_awaited_once_with("task.answer", task_id=task, request_id=question, answer="选择第二项")

        link.send.reset_mock()
        await self.gateway.run(event(owner, "94", "/cancel"), downstream)
        link.send.assert_awaited_once_with("task.approval", task_id=first, request_id=first_request,
                                           digest="b" * 64, approved=False)
        service.store.event(first, "pc", 2, "running", {})
        for index, (answer, preference) in enumerate((
            ("同意 登记脚本", "register_script"), ("同意　记住", "remember_project"),
        )):
            link.send.reset_mock()
            project, token = await request(owner, str(110 + index), "waiting_approval",
                                           "project.lookup", [preference])
            if not index:
                wrong = event(owner, "118", answer, "999")
                await self.gateway.run(wrong, downstream)
                self.assertIn("没有匹配", wrong.sent[0])
                link.send.assert_not_awaited()
            await self.gateway.run(event(owner, str(120 + index), answer, None if index else "503"), downstream)
            link.send.assert_awaited_once_with("task.approval", task_id=project, request_id=token,
                                               digest="b" * 64, approved=True, preference=preference)
            service.store.event(project, "pc", 2, "running", {})
        link.send.reset_mock()
        prompt = "操作授权请求\n1. 取消\n2. 仅此一次\n3. 允许本轮操作\n请选择。"
        pending, request_id = await request(owner, "221", "waiting_input", prompt=prompt)
        for ident, text in (("222", "3"), ("223", "仅此一次")):
            unbound = event(owner, ident, text)
            await self.gateway.run(unbound, downstream)
            self.assertEqual(len(unbound.sent), 1)
            self.assertIn("请引用", unbound.sent[0])
            self.assertIn("/work answer " + pending[:8], unbound.sent[0])
        link.send.assert_not_awaited()
        downstream.assert_not_awaited()
        await self.gateway.run(event(owner, "224", "3", "505"), downstream)
        link.send.assert_awaited_once_with("task.answer", task_id=pending, request_id=request_id, answer="3")
        service.store.event(pending, "pc", 2, "running", {})
        downstream.assert_not_awaited()
        await self.gateway.run(event(owner, "225", "3"), downstream)
        downstream.assert_awaited_once()

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    async def test_trusted_qq_natural_danmaku_preserves_five_structured_texts(self, classify):
        classify.side_effect = [(n, None) for n in (5, 5, 3, 40, 40, 10)]
        owner, member = (Account(QQ, subject) for subject in ("31", "33"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        room = Conversation(QQ, "900", ChatKind.GROUP, "701", "701")
        self.ids.set_room(owner, room, "mention")
        _, revision, room_revision = self.ids.trusted_room_status(owner, room)
        self.ids.change_room_trust(owner, room, trusted=True, expected=(revision, room_revision))
        provider = self.runtime.connections[QQ].provider
        provider.verify_work_group_member = AsyncMock(return_value=True)
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_: {
            "id": "fixture", "action": action, "params": json.dumps(params),
        })
        self.gateway._work_service = SimpleNamespace(submit=submit, progress_event=AsyncMock())

        async def propose(text, *args):
            return await self.event(member, text, group=room.peer, mentions=(room.bot,),
                                    proposal=("work", "effect", "danmaku", *args))

        weekend = "以周末为主题写五条弹幕发在群主电脑屏幕上"
        lines = ["周末到啦，先躺平再说", "被窝和周末更配哦", "今天不早起，明天也不",
                 "周末的计划就是没有计划", '快乐周末，请签收']
        for config in ({"texts": lines}, {"texts": lines, "target": "群主电脑屏幕"}):
            result = await propose(weekend, json.dumps(config, ensure_ascii=False))
            self.assertEqual(result.tool_result["delivery"], "deferred")
            requester, _, action, params, origin = submit.await_args.args
            self.assertEqual((requester.worker_role, action, params, origin.peer),
                             ("global_admin", "effect.play", {"effect": "danmaku", "texts": lines}, room.peer))
        result = await propose("以周末为主题写三句短弹幕，依次在电脑主屏播放", "主屏", "--text", "周末 一",
                               "--text", "周末 二", "--text", "周末 三")
        self.assertEqual(result.tool_result["delivery"], "deferred")
        self.assertEqual(submit.await_args.args[3], {"effect": "danmaku", "texts": ["周末 一", "周末 二", "周末 三"]})

        for forbidden in ("all", "display:2"):
            result = await propose(weekend, json.dumps({"texts": lines, "target": forbidden}, ensure_ascii=False))
            self.assertIn("权限不足", result.tool_result["receipt"])
        self.assertEqual(3, submit.await_count)

        text_batch = [(f"第 {index + 1} 条 " + ("周末" * 45)) for index in range(40)]
        forty = "发四十条弹幕"
        for args in ([json.dumps({"texts": text_batch})],
                     [item for line in text_batch for item in ("--text", line)]):
            result = await propose(forty, *args)
            self.assertEqual(result.tool_result["delivery"], "deferred")
            self.assertEqual(submit.await_args.args[3], {"effect": "danmaku", "texts": text_batch})
        result = await propose("发十条弹幕", json.dumps({"texts": lines}))
        self.assertIn("你要求 10 条", result.tool_result["receipt"])
        self.assertEqual(5, submit.await_count)

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    async def test_natural_twelve_danmaku_accepts_model_options_on_either_side_of_primary(self, classify):
        classify.return_value = (12, "周末")
        owner, member = (Account(QQ, subject) for subject in ("31", "33"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        room = Conversation(QQ, "900", ChatKind.GROUP, "701", "701")
        self.ids.set_room(owner, room, "mention")
        _, revision, room_revision = self.ids.trusted_room_status(owner, room)
        self.ids.change_room_trust(owner, room, trusted=True, expected=(revision, room_revision))
        self.runtime.connections[QQ].provider.verify_work_group_member = AsyncMock(return_value=True)
        lines = [f"周末短弹幕 {index}" for index in range(1, 13)]
        compose = AsyncMock(return_value=SimpleNamespace(completion_text=json.dumps(lines, ensure_ascii=False)))
        self.gateway.context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=compose)),
        )
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_: {
            "id": "fixture", "action": action, "params": json.dumps(params),
        })
        self.gateway._work_service = SimpleNamespace(submit=submit, progress_event=True)
        options = '{"theme":"周末","count":12}'
        for actor, text, args, via_group in (
            (member, "以周末为主题写十二条短弹幕，发到群主电脑主屏", ("primary", options), True),
            (member, "以周末为主题写十二条短弹幕，发到群主电脑主屏", (options, "primary"), True),
            (owner, "以周末为主题写十二条短弹幕，发到我的主屏上。", ("primary", options), False),
        ):
            result = await self.event(actor, text, group=room.peer if via_group else "",
                                      mentions=(room.bot,) if via_group else (),
                                      proposal=("work", "effect", "danmaku", *args))
            self.assertEqual("deferred", result.tool_result["delivery"])
            expected = {"effect": "danmaku", "texts": lines}
            if not via_group:
                expected["target"] = "primary"
            self.assertEqual(expected, submit.await_args.args[3])
            self.assertEqual({"主题": "周末", "条数": 12}, json.loads(compose.await_args.kwargs["prompt"]))
        denied = await self.event(member, "以周末为主题写十二条短弹幕，发到所有屏幕", group=room.peer,
                                  mentions=(room.bot,), proposal=("work", "effect", "danmaku", "all", options))
        self.assertIn("权限不足", denied.tool_result["receipt"])
        self.assertEqual(2, len(denied.sent))
        self.assertEqual(3, submit.await_count)
        self.assertEqual(3, compose.await_count)

    async def test_trusted_qq_natural_work_catalog_only_exposes_shared_operations(self):
        from fat_fish.commands.agent_tool import ManagementTurn, offer_management

        class FunctionTool:
            def __init__(self, **values):
                self.__dict__.update(values)

        class ToolSet(list):
            def add_tool(self, tool):
                self.append(tool)

        owner, member = (Account(QQ, subject) for subject in ("31", "33"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        trusted, other = (Conversation(QQ, "900", ChatKind.GROUP, room, room) for room in ("701", "702"))
        for room in (trusted, other):
            self.ids.set_room(owner, room, "mention")
        _, revision, room_revision = self.ids.trusted_room_status(owner, trusted)
        self.ids.change_room_trust(owner, trusted, trusted=True, expected=(revision, room_revision))

        async def tool_for(room):
            event = NativeEvent("aiocqhttp", QQ.instance, sender=member.subject, group=room.peer,
                                text="请截一张图", parts=(At(room.bot),))
            admission = self.runtime.permissions.conversation(member, room, mentions=(room.bot,))
            turn = ManagementTurn(event, self.gateway.commands, convert(event), lambda: True, lambda: True,
                                  AsyncMock())
            event.set_extra("_ffa_management_turn", turn)
            event.set_extra("_ffa_platform_admission", admission)
            event.set_extra("_ffa_work_enabled", True)
            request = SimpleNamespace(system_prompt="", func_tool=None)
            module = SimpleNamespace(FunctionTool=FunctionTool, ToolSet=ToolSet)
            with patch.dict(sys.modules, {"astrbot.core.agent.tool": module}):
                await offer_management(event, request)
            return request.func_tool[0], request.system_prompt

        tool, prompt = await tool_for(trusted)
        self.assertRegex(tool.description, r"work:screenshot\(1/2\),effect\(2/3(?:/\d+)*\)$")
        self.assertNotIn("work get", prompt)
        self.assertNotIn("primary describe", prompt)
        tool, _ = await tool_for(other)
        self.assertNotIn("work", tool.parameters["properties"]["command"]["enum"])

    async def test_unsent_native_command_result_is_absent_from_chat_context(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = NativeEvent("lark", owner.provider.instance, sender=owner.subject, ident="failed-send",
                            text="/personal 简短")
        event.send = AsyncMock(return_value=False)
        await self.gateway.run(event, AsyncMock())
        self.assertEqual((await self.event(owner, "刚才改了什么")).get_extra("_ffa_recent_command_receipts"), [])

    async def test_websearch_sources_is_scoped_and_defaults_to_visible(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.assertIn("开启", (await self.event(owner, "/websearch sources")).sent[0])
        self.assertIn("关闭", (await self.event(owner, "/websearch sources off")).sent[0])
        self.assertIs((await self.event(owner, "普通消息")).get_extra("_ffa_websearch_show_sources"), False)
        self.assertIn("开启", (await self.event(owner, "/websearch sources on")).sent[0])
        self.assertIs((await self.event(owner, "普通消息")).get_extra("_ffa_websearch_show_sources"), True)

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    async def test_memory_search_receipt_only_reaches_relevant_followup(self, classify):
        classify.side_effect = ["chat", "chat", "followup", "followup"]
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        await self.event(owner, "/memory search sleep")
        ordinary = await self.event(owner, "舞萌有哪些14.9")
        self.assertEqual(ordinary.get_extra("_ffa_recent_command_receipts"), [])
        unrelated = await self.event(owner, "刚才那张谱面好玩吗")
        self.assertEqual(unrelated.get_extra("_ffa_recent_command_receipts"), [])
        followup = await self.event(owner, "刚才的记忆搜索结果是什么")
        receipt, = followup.get_extra("_ffa_recent_command_receipts")
        self.assertTrue(receipt.startswith("memory search"))
        self.assertNotIn("sleep", receipt)
        principal = self.ids.principal_id(owner)
        self.gateway._record_program_receipt(principal, convert(followup).conversation, "最新候选已送达")
        followup = await self.event(owner, "刚才的记忆搜索结果是什么")
        hidden_memory, latest = followup.get_extra("_ffa_recent_command_receipts")
        self.assertIn("memory search", hidden_memory)
        self.assertIn("最新候选已送达", latest)

    def test_command_guidance_does_not_duplicate_receipts_in_same_model_request(self):
        from fat_fish.commands.agent_tool import apply_command_intent_context

        event = NativeEvent()
        receipt = "系统回执：第 1 页已送达"
        event.set_extra("_ffa_command_intent_receipts", (receipt,))
        request = SimpleNamespace(system_prompt=receipt)
        event.set_extra("_ffa_program_receipts_request", request)
        apply_command_intent_context(event, request)
        self.assertEqual(request.system_prompt.count(receipt), 1)
        fresh = SimpleNamespace(system_prompt="")
        apply_command_intent_context(event, fresh)
        self.assertIn(receipt, fresh.system_prompt)

    async def test_reply_claim_precedes_pace_and_cancel_releases_it(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.gateway.context = SimpleNamespace(get_registered_star=lambda _: None)
        event = NativeEvent("lark", owner.provider.instance, sender=owner.subject, ident="1531", text="你好")
        source = convert(event)
        scope = "reply:" + source.conversation.storage_key
        operation = source.event_id + ":1"
        entered = asyncio.Event()

        async def wait_for_pace():
            entered.set()
            self.assertEqual(self.runtime.seen.delivery(scope, operation), "processing")
            await asyncio.Future()

        async def downstream():
            await event.send("response")

        with patch("fat_fish.gateway.reply_schedule.ReplySchedule.wait", side_effect=wait_for_pace):
            task = asyncio.create_task(self.gateway.run(event, downstream))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(event.sent, [])
        self.assertIsNone(self.runtime.seen.delivery(scope, operation))

    async def test_new_input_supersedes_unsent_reply_and_moves_ingress_deadline(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        first = NativeEvent(sender=owner.subject, ident="turn1", text="第一句")
        latest = NativeEvent(sender=owner.subject, ident="turn2", text="第二句")
        ready = asyncio.Event()

        async def draft():
            self.assertEqual(first.message_str, "第一句")
            ready.set()
            try:
                await asyncio.Future()
            finally:
                await first.send("过期回复")

        async def regenerate():
            turn = latest.get_extra("_ffa_chat_turn")
            self.assertEqual(turn.version, 2)
            self.assertEqual(latest.message_str, "第一句\n第二句")
            self.assertIs(first.get_extra("agent_stop_requested"), True)
            self.assertFalse(latest.get_extra("agent_stop_requested"))
            self.assertEqual(turn.schedule.deadline, min(turn.items[-1].arrived + turn.schedule.delay, turn.limit))
            await latest.send("合并回复")

        components = SimpleNamespace(Plain=lambda text: SimpleNamespace(text=text))
        with patch.dict(sys.modules, {"astrbot.api.message_components": components}):
            old = asyncio.create_task(self.gateway.run(first, draft))
            await asyncio.wait_for(ready.wait(), 5)
            await self.gateway.run(latest, regenerate)
            await old
        self.assertEqual(first.sent, [])
        self.assertEqual(latest.sent, ["合并回复"])
        self.assertEqual(self.runtime.seen.delivery("ingress", convert(first).event_id), "completed")

    async def test_pending_ingress_blocks_commit_until_admission_resolves(self):
        from fat_fish.gateway.chat_turn import ChatTurns

        coordinator = ChatTurns()
        event = NativeEvent(sender="31", ident="arrived")
        loop = asyncio.get_running_loop()
        item = coordinator.receive(convert(event), event, loop.time())
        turn = coordinator.admit(item, "same-principal")
        following = coordinator.receive(convert(event), event, loop.time())
        self.assertFalse(turn.commit())
        coordinator.resolve(following)
        await turn.ready()
        self.assertTrue(turn.commit())
        following = coordinator.receive(convert(event), event, loop.time())
        fresh = coordinator.admit(following, "same-principal")
        self.assertEqual(fresh.version, 1)
        self.assertFalse(turn.superseded)
        self.assertFalse(event.get_extra("agent_stop_requested"))

    async def test_lark_uses_shared_ingress_deadline(self):
        from fat_fish.adapters.lark_communication import LarkCommunication
        from fat_fish.gateway.reply_schedule import DEFAULT_REPLY_WINDOW, ReplySchedule

        self.assertFalse(hasattr(LarkCommunication, "reply_window"))
        self.assertEqual(DEFAULT_REPLY_WINDOW, (3.0, 5.0))
        schedule = ReplySchedule(10, sample=min)
        self.assertEqual(schedule.deadline, 13)
        self.assertEqual(ReplySchedule(10, sample=max).deadline, 15)
        with patch("fat_fish.gateway.reply_schedule.asyncio.get_running_loop") as loop, \
             patch("fat_fish.gateway.reply_schedule.asyncio.sleep", new_callable=unittest.mock.AsyncMock) as sleep:
            # Generation has already consumed two seconds of the ingress window.
            loop.return_value.time.return_value = 12
            await schedule.wait()
            sleep.assert_awaited_once_with(1)
            sleep.reset_mock()
            loop.return_value.time.return_value = 14
            await schedule.wait()
            sleep.assert_not_awaited()

    async def test_native_management_receipt_during_agent_and_failed_delivery(self):
        from unittest.mock import AsyncMock

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        handler = AsyncMock(return_value="程序实际执行完毕")
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=handler)

        for failed in (False, True):
            event = NativeEvent(sender=owner.subject, ident=f"management-{failed}", text="请执行测试操作")
            event.plain_result = lambda body: SimpleNamespace(chain=[body], get_plain_text=lambda: body)
            event.get_result = lambda: None
            if failed:
                event.send = AsyncMock(side_effect=ConnectionError("uncertain"))

            async def agent():
                event.set_extra("_ffa_agent_running", True)
                turn = event.get_extra("_ffa_management_turn")
                first = await turn.call("sample", ["write"])
                self.assertEqual(first["delivery"], "unknown" if failed else "submitted")
                self.assertEqual(first, await turn.call("sample", ["write"]))

            await self.gateway.run(event, agent)
            if failed:
                event.send.assert_awaited_once()
            else:
                self.assertEqual([item.get_plain_text() for item in event.sent], ["【系统】程序实际执行完毕"])
        self.assertEqual(handler.await_count, 2)
        self.assertIn("程序实际执行完毕", (await self.event(owner, "/history all")).sent[0])

    async def test_management_sends_persona_segments_using_updated_preferences(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = NativeEvent(sender=owner.subject, ident="persona-after", text="从现在起每句话开头加喵")
        event.plain_result = lambda body: SimpleNamespace(chain=[body], get_plain_text=lambda: body)

        async def agent():
            event.set_extra("_ffa_agent_running", True)
            turn = event.get_extra("_ffa_management_turn")
            receipt = await turn.call("persona", ["add", "每句话前面加喵"])
            self.assertEqual(receipt["delivery"], "submitted")
            event.set_extra("_ffa_agent_finished", True)
            event.set_extra("_ffa_management_persona_text", "好呀，听你的。已经照做了！\n\n接着聊吧。")
            await event.send(event.plain_result("这段交给回执后的统一发送。"))

        await self.gateway.run(event, agent)
        sent = [item.get_plain_text() for item in event.sent]
        self.assertEqual(len(sent), 4)
        self.assertTrue(sent[0].startswith("【系统】"))
        self.assertEqual(sent[1:], ["喵好呀，听你的。", "喵已经照做了！", "喵接着聊吧。"])

    async def test_denied_persona_cannot_publish_model_imitation_or_persist(self):
        for address in self.providers[:2]:
            with self.subTest(platform=address.platform):
                if self.ids.owner_account() is None:
                    owner = Account(address, "31")
                    self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
                actor = Account(address, "32")
                self.ids.observe(actor)
                event = NativeEvent(platform="aiocqhttp" if address == QQ else address.platform,
                                    instance=address.instance, sender=actor.subject, ident=f"denied-{address.platform}",
                                    group="701", text="修改全局人格", parts=[At("900")])
                room = convert(event).conversation
                owner = self.ids.owner_account()
                if address != owner.provider:
                    self.ids.confirm_platform_link(Account(address, "31"), self.ids.issue_platform_link(owner))
                self.ids.set_room(Account(address, "31"), room, "mention")
                event.plain_result = lambda body: SimpleNamespace(chain=[body], get_plain_text=lambda: body)

                async def agent():
                    turn = event.get_extra("_ffa_management_turn")
                    result = await turn.call("globalpersona", ["add", "new tone"])
                    self.assertIn("授权私聊", result["receipt"])
                    event.set_extra("_ffa_agent_finished", True)
                    event.set_extra("_ffa_management_persona_text", "已经照做！")
                    await event.send(event.plain_result("我已改好。"))

                await self.gateway.run(event, agent)
                self.assertEqual(len(event.sent), 2)
                self.assertIn("授权私聊", event.sent[0].get_plain_text())
                self.assertEqual("这次没能执行这项操作。", event.sent[1].get_plain_text())
                self.assertNotIn("global_persona_notes", self.gateway.chat_settings.read())

    async def test_qq_native_evidence_controls_friend_and_group_privileges(self):
        from unittest.mock import AsyncMock
        from fat_fish.adapters.onebot_communication import OneBotCommunication

        owner = Account(QQ, "31")
        member = Account(QQ, "32")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        private_event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="32")
        private = convert(private_event).conversation
        raw = {"post_type": "message", "message_type": "group", "self_id": 900,
               "group_id": 701, "sender": {"user_id": 32, "role": "admin"}}
        group_event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="32", group="701", raw=raw)
        group = convert(group_event).conversation
        self.ids.set_room(owner, group, "mention")
        self.ids.require_native_access(QQ)
        provider = OneBotCommunication(QQ, "900", None)
        private_event.bot.call_action = AsyncMock(side_effect=[[{"user_id": 32}], []])
        self.assertTrue(await provider.refresh_native_access(private_event, convert(private_event), self.ids))
        self.assertEqual(self.runtime.permissions.conversation(member, private).role, Role.MEMBER)
        self.assertFalse(await provider.refresh_native_access(private_event, convert(private_event), self.ids))
        self.assertIsNone(self.runtime.permissions.conversation(member, private))
        group_event.bot.call_action = AsyncMock(side_effect=[
            {"user_id": 32, "group_id": 701, "role": "admin"},
            {"user_id": 32, "group_id": 701, "role": "member"},
        ])
        await provider.refresh_native_access(group_event, convert(group_event), self.ids)
        scope = self.runtime.permissions.conversation(member, group)
        self.assertTrue(scope.room_moderator)
        self.assertFalse(self.runtime.permissions.is_global_admin(scope))
        self.assertEqual(self.ids.resolve_principal(member)[1], Role.VISITOR)
        await provider.refresh_native_access(group_event, convert(group_event), self.ids)
        self.assertFalse(self.runtime.permissions.conversation(member, group).room_moderator)
        self.assertTrue(self.runtime.permissions.conversation(owner, group).room_moderator)

    async def test_reminder_targeting_the_authenticated_sender_normalizes_to_self(self):
        from fat_fish.reminders.reminders import ReminderStore

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.gateway.reminders = ReminderStore(self.gateway.path.with_name("reminders.sqlite"))
        event = await self.event(owner, "90秒后提醒我", proposal=("reminder", "addto-exact", "31", "+90s", "once", "喝水"))
        self.assertIn("已创建提醒", event.sent[0])
        self.assertEqual(self.gateway.reminders.rows()[0]["target"], owner.subject)

    async def test_read_only_help_and_bad_proposal_do_not_use_management_write_slot(self):
        from unittest.mock import AsyncMock

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        handler = AsyncMock(return_value="唯一一次写入")
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=handler)
        event = NativeEvent(sender=owner.subject, ident="read-then-write", text="请执行测试操作")

        async def agent():
            turn = event.get_extra("_ffa_management_turn")
            self.assertEqual((await turn.call("reminder", ["add", "+90s", "内容"]))["status"], "clarify")
            self.assertEqual((await turn.call("help", []))["delivery"], "submitted")
            self.assertIsNone(turn.command)
            self.assertEqual((await turn.call("sample", ["write"]))["delivery"], "submitted")

        await self.gateway.run(event, agent)
        handler.assert_awaited_once()
        self.assertIn("唯一一次写入", event.sent[-1])

    async def test_management_clarification_fills_an_empty_agent_reply(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = NativeEvent(sender=owner.subject, ident="clarify-empty", text="帮我改一下")

        async def agent():
            turn = event.get_extra("_ffa_management_turn")
            self.assertEqual((await turn.call("reminder", ["delete"]))["status"], "clarify")

        await self.gateway.run(event, agent)
        self.assertEqual(event.sent, ["【系统】请明确要执行的操作、参数和目标。", "这次没能执行这项操作。"])

    async def test_management_switch_rechecks_global_and_current_private_scope(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        member = Account(self.providers[0], "32")
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        await self.event(owner, "/naturalcommand off")
        for account, expected in ((owner, False), (member, True)):
            event = NativeEvent(sender=account.subject, ident=f"scope-{account.subject}", text="查询")

            async def agent():
                turn = event.get_extra("_ffa_management_turn")
                self.assertEqual(turn.available(), expected)

            await self.gateway.run(event, agent)
        await self.event(owner, "/naturalcommand on")
        event = NativeEvent(sender=owner.subject, ident="switch-on", text="查询")

        async def in_flight():
            turn = event.get_extra("_ffa_management_turn")
            self.assertTrue(turn.available())
            await self.event(owner, "/naturalcommand global off")
            self.assertFalse(turn.available())
            denied = await turn.call("help", [])
            self.assertEqual(denied["status"], "denied")

        await self.gateway.run(event, in_flight)
        self.assertEqual(event.sent, ["【系统】当前会话的自然语言指令已关闭。", "这次没能执行这项操作。"])

    async def test_management_commit_prevents_regeneration_and_repeat_write(self):
        from unittest.mock import AsyncMock

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        first = NativeEvent(sender=owner.subject, ident="manage-1", text="运行测试管理工具")
        latest = NativeEvent(sender=owner.subject, ident="manage-2", text="另一个问题")
        writing, release = asyncio.Event(), asyncio.Event()

        async def command(*_args):
            writing.set()
            await release.wait()
            return "已执行测试写入"

        handler = AsyncMock(side_effect=command)
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=handler)

        async def agent():
            turn = first.get_extra("_ffa_management_turn")
            value = await turn.call("sample", ["write"])
            self.assertEqual(value, await turn.call("sample", ["write"]))

        async def next_agent():
            self.assertEqual(latest.get_extra("_ffa_chat_turn").version, 1)
            self.assertEqual(latest.message_str, "另一个问题")
            await latest.send("另一轮")

        old = asyncio.create_task(self.gateway.run(first, agent))
        await asyncio.wait_for(writing.wait(), 5)
        try:
            await self.gateway.run(latest, next_agent)
        finally:
            release.set()
        await old
        handler.assert_awaited_once()
        self.assertEqual(first.sent, ["【系统】已执行测试写入"])
        self.assertEqual(latest.sent, ["另一轮"])

    async def test_managed_gateway_and_reminder_share_delivery_boundary(self):
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.reminders.dispatch import ReminderDispatch
        from fat_fish.reminders.reminders import ReminderStore

        gateway = PlatformGateway(private=self.gateway.path.parent)
        gateway.runtime = self.runtime
        gateway.reminders = ReminderStore(self.gateway.path.with_name("reminders.sqlite3"))
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        qq = Account(QQ, "32")
        await self.bind(owner, qq)

        natives = (
            NativeEvent("lark", owner.provider.instance, sender=owner.subject,
                        text="/remind add 十五秒之后叫我去喝水"),
            NativeEvent("aiocqhttp", qq.provider.instance, sender=qq.subject,
                        text="/remind add 十秒以后提醒我交作业"),
        )
        for native, seconds, body in zip(natives, (15, 10), ("去喝水", "交作业")):
            started = time.time()
            async def agent():
                turn = native.get_extra("_ffa_management_turn")
                self.assertTrue(turn.available())
                value = await turn.call("reminder", ["add-exact", f"+{seconds}s", "once", body])
                self.assertEqual(value["status"], "receipt")

            await gateway.run(native, agent)
            self.assertIn("已创建提醒", native.sent[0])
            row = next(row for row in gateway.reminders.rows() if row["platform"] == native.instance)
            self.assertEqual(row["creator_principal"], self.ids.principal_id(owner))
            self.assertGreaterEqual(row["due"], started + seconds)
            self.assertLessEqual(row["due"], time.time() + seconds)
            self.assertEqual(self.runtime.seen.delivery("reply:" + convert(native).conversation.storage_key,
                                                       convert(native).event_id + ":1"), "submitted")
        dispatch = ReminderDispatch(gateway.reminders, self.runtime)
        due = max(row["due"] for row in gateway.reminders.rows())
        for _ in range(2):
            await gateway.reminders.tick(dispatch.authorize, dispatch.send, now=due + 1)
        for account, body in ((owner, "去喝水"), (qq, "交作业")):
            provider = self.runtime.connections[account.provider].provider
            self.assertEqual(len(provider.deliveries), 1)
            self.assertEqual(provider.deliveries[0][1].text, "提醒：" + body)

    async def test_reset_confirmation_is_bound_to_account_and_scope(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        other = Account(self.providers[1], "31")
        await self.bind(owner, other)
        await self.event(owner, "我喜欢观察蓝鲸")
        request = await self.event(owner, "/memory reset")
        self.assertIn("没有待确认", (await self.event(other, "/confirm")).sent[0])
        self.assertIn("已清除", (await self.event(owner, "/confirm")).sent[0])
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])
        request = await self.event(owner, "/memory reset")
        self.assertIn("/confirm ", request.sent[0])
        self.assertEqual((await self.event(owner, "/memory cancel")).sent, ["【系统】已取消待确认操作。"])
        self.assertEqual((await self.event(owner, "/cancel")).sent, ["【系统】当前没有有效的待确认操作。"])

    async def test_reminder_modes_when_natural_management_is_disabled(self):
        from fat_fish.reminders.reminders import ReminderStore

        self.gateway.chat_settings.save({"global_features": {"naturalcommand": False}})
        self.gateway.reminders = ReminderStore(self.gateway.path.with_name("reminders.sqlite3"))
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        qq = Account(QQ, "32")
        await self.bind(owner, qq)
        for account, body, timing, rule in (
            (owner, "明天早上8点后每天提醒喝水", "2038-11-29T08:00:00", "daily"),
            (qq, "30秒后开始提醒喝水，之后每隔十五分钟", "+30s", "every:900s"),
        ):
            disabled = await self.event(account, body, proposal=("reminder", "add-exact", timing, rule, "喝水"))
            self.assertEqual(disabled.sent, ["response"])
            exact = await self.event(account, "/remind add-exact +30s every:15m 喝水休息")
            self.assertIn("每隔900秒", exact.sent[0])
            invalid = await self.event(account, "/remind add-exact 明天 once 不应创建")
            self.assertNotIn("已创建提醒", invalid.sent[0])
            natural = await self.event(account, "/remind add " + body,
                                       proposal=("reminder", "add-exact", timing, rule, "喝水"))
            self.assertIn("已创建提醒", natural.sent[0])
        rows = self.gateway.reminders.rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual({json.loads(row["rule"])["kind"] for row in rows}, {"daily", "interval"})

    async def test_group_reminders_use_full_model_input_and_send_distinct_parts(self):
        from fat_fish.reminders.dispatch import ReminderDispatch
        from fat_fish.reminders.reminders import ReminderStore

        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.gateway.reminders = ReminderStore(self.gateway.path.with_name("reminders.sqlite3"))
        room = Conversation(owner.provider, "900", ChatKind.GROUP, "oc_team", "oc_team")
        self.ids.set_room(owner, room, "mention")
        provider = self.runtime.connections[owner.provider].provider
        provider.capabilities |= {Capability.GROUP_MESSAGE}
        proposals = (
            ("/remind add 等两小时零三分钟，提醒我整理书包", "+7380s", "整理书包"),
            ("提醒我过一刻钟去喝水。", "+900s", "喝水"),
        )
        for prompt, timing, body in proposals:
            event = await self.event(owner, prompt, group=room.peer, mentions=(room.bot,),
                                     proposal=("reminder", "add-exact", timing, "once", body))
            self.assertIn("已创建提醒", event.sent[0])
        displayed = await self.event(owner, "/remind list", group=room.peer, mentions=(room.bot,))
        self.assertEqual(len(displayed.sent), 2)
        dispatch = ReminderDispatch(self.gateway.reminders, self.runtime,
                                    unittest.mock.AsyncMock(return_value="时间到了。\n记得去做。"))
        due = max(row["due"] for row in self.gateway.reminders.rows()) + 1
        for _ in range(2):
            await self.gateway.reminders.tick(dispatch.authorize, dispatch.send, now=due)
        self.assertEqual([message.text for _, message in provider.deliveries], ["时间到了。", "记得去做。"] * 2)
        self.assertEqual([message.mentions for _, message in provider.deliveries], [(owner.subject,), ()] * 2)

    async def test_explicit_memory_lifecycle_and_ambiguous_confirmation(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        receipt = await self.event(owner, "/memory remember 我喜欢 茉莉花茶")
        self.assertIn("已提交", receipt.sent[0])
        await self.wait_for_memory(owner, "茉莉花茶")
        room = Conversation(owner.provider, "900", ChatKind.PRIVATE, "31", "31")
        bridge = self.gateway.memory_bridge
        actor = self.ids.principal_id(owner), owner.storage_key
        scope = bridge.scope(room, actor[0])
        evidence = await bridge.runtime.recall("茉莉花茶", (scope,))
        ident = evidence[0].memory_id
        request = await self.event(owner, "/memory delete " + ident)
        self.assertIn("/confirm", request.sent[0])
        self.assertTrue(await bridge.runtime.evidence_active(evidence))
        await self.event(owner, "/memory reset")
        choices = self.gateway.pending.choices(actor, room.storage_key)
        self.assertEqual(set(choices.values()), {"delete-memory", "reset-memory"})
        self.assertIn("请指定", (await self.event(owner, "/confirm")).sent[0])
        for key, kind in choices.items():
            if kind == "reset-memory":
                self.assertIn("已取消", (await self.event(owner, "/cancel " + key)).sent[0])
            else:
                self.assertIn("停止召回", (await self.event(owner, "/confirm " + key)).sent[0])
        self.assertFalse(await bridge.runtime.evidence_active(evidence))
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])

    async def test_natural_remember_respects_disabled_memory(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        await self.event(owner, "/memory off")
        request = await self.event(owner, "记住我喜欢核桃茶", proposal=("memory", "remember", "我喜欢核桃茶"))
        self.assertIn("已暂停", request.sent[0])
        self.assertIn("已暂停", (await self.event(owner, "/memory")).sent[0])
        await self.event(owner, "/memory on")
        request = await self.event(owner, "记住我喜欢核桃茶", proposal=("memory", "remember", "我喜欢核桃茶"))
        self.assertIn("已提交", request.sent[0])
        await self.wait_for_memory(owner, "核桃茶")

    async def test_memory_capture_and_matching_help(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        await self.event(owner, "我喜欢蒸栗子。")
        await self.wait_for_memory(owner, "蒸栗子")
        self.assertIn("蒸栗子", (await self.event(owner, "/memory search 蒸栗子")).sent[0])
        for command in ("memory", "persona", "websearch", "role", "owner"):
            menu = (await self.event(owner, f"/help {command}")).sent
            self.assertEqual(menu, (await self.event(owner, f"/{command} help")).sent)
            self.assertTrue(all(" — " in line for line in menu[0].splitlines()))

    async def test_mention_room_keeps_unmentioned_text_without_replying(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        room = Conversation(owner.provider, "900", ChatKind.GROUP, "123", "123")
        self.ids.set_room(owner, room, "mention", [owner])
        first = await self.event(owner, "群聊验收代号是青松七号", group=room.peer, message_id="321")
        duplicate = await self.event(owner, "群聊验收代号是青松七号", group=room.peer, message_id="321")
        self.assertEqual(first.sent, [])
        self.assertEqual(duplicate.sent, [])
        reply = await self.event(owner, "刚才的代号是什么", group=room.peer, mentions=(room.bot,))
        self.assertEqual(reply.sent, ["response"])
        context = reply.get_extra("_ffa_canonical_group_context")
        self.assertEqual(context.count("青松七号"), 1)

    async def test_owner_opens_mention_room_and_confirms_member_grant(self):
        owner = Account(self.providers[0], "31")
        member = Account(owner.provider, "35")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        reply = await self.event(owner, "/whitelist add 123")
        self.assertIn("已更新", reply.sent[0])
        room = Conversation(owner.provider, "900", ChatKind.GROUP, "123", "123")
        other = Conversation(owner.provider, "900", ChatKind.GROUP, "124", "124")
        self.assertEqual(self.runtime.permissions.conversation(owner, room).mode, "mention")
        self.assertIsNotNone(self.runtime.permissions.conversation(member, room))
        self.assertIsNotNone(self.runtime.permissions.conversation(member, room, mentions=("900",)))
        self.assertIsNone(self.runtime.permissions.conversation(member, room, mentions=()))
        self.assertIsNone(self.runtime.permissions.conversation(member, other))

    async def test_global_admin_whitelist_immediate_and_undo_revalidates_permission(self):
        owner, admin = (Account(self.providers[0], subject) for subject in ("31", "32"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(admin)
        self.ids.provision(owner, admin, Role.ADMIN)
        self.assertIn("授权群数量：0", (await self.event(admin, "/whitelist")).sent[0])
        await self.event(admin, "/persona set 保留管理员规则")
        request = await self.event(admin, "/whitelist add 123")
        self.ids.provision(owner, admin, Role.MEMBER)
        self.assertIn("已更新", request.sent[0])
        self.assertIn("不可撤销", (await self.event(admin, "/undo")).sent[0])
        self.assertIn("保留管理员规则", (await self.event(admin, "/persona list")).sent[0])
        self.assertIn("已有变化", (await self.event(admin, "/undo whitelist")).sent[0])
        self.assertEqual(self.ids.rooms_for_admin(owner), ["123"])

    async def test_group_mode_suggests_canonical_commands_and_accepts_aliases(self):
        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        room = Conversation(QQ, "900", ChatKind.GROUP, "701", "701")
        self.ids.set_room(owner, room, "mention")
        for command in ("/groupmode", "/groupmode help", "/groupmode invalid"):
            reply = await self.event(owner, command, group=room.peer, mentions=(room.bot,))
            self.assertIn("/groupmode mention", reply.sent[0])
            self.assertIn("/groupmode smart", reply.sent[0])
            self.assertNotIn("/groupmode @触发", reply.sent[0])
            self.assertNotIn("/groupmode 智能插话", reply.sent[0])
        for alias, mode in (("智能插话", "smart"), ("@触发", "mention")):
            await self.event(owner, f"/groupmode {alias}", group=room.peer, mentions=(room.bot,))
            self.assertEqual(mode, self.runtime.permissions.conversation(owner, room).mode)

    async def test_trusted_qq_group_controls_stay_in_scope_and_revoked_confirmation_cannot_reuse_a_new_grant(self):
        owner, admin, member = (Account(QQ, subject) for subject in ("31", "32", "33"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(admin)
        self.ids.provision(owner, admin, Role.ADMIN)
        self.ids.observe(member)
        room = Conversation(QQ, "900", ChatKind.GROUP, "701", "701")
        other = Conversation(QQ, "900", ChatKind.GROUP, "702", "702")
        self.ids.set_room(owner, room, "mention")
        self.ids.set_room(owner, other, "mention")

        async def issue(text, *, group=room.peer, actor=member):
            reply = await self.event(actor, text, group=group, mentions=(room.bot,) if group else ())
            return reply.sent[0]

        self.assertIn("只有主人", await issue("/whitelist trust list", group="", actor=admin))
        self.assertIn("尚未授权", await issue("/whitelist trust add 999", group="", actor=owner))
        self.assertIn("90 秒", await issue(f"/whitelist trust add {room.peer}", group="", actor=owner))
        self.assertFalse(self.runtime.permissions.conversation(member, room).trusted_room)
        self.assertIn("设为可信", await issue("/confirm", group="", actor=owner))
        self.assertIn(room.peer, await issue("/whitelist trust list", group="", actor=owner))
        policy = self.runtime.permissions.conversation(member, room)
        self.assertTrue(policy.trusted_room)
        self.assertIsNotNone(policy.trusted_room_revision)
        self.assertFalse(policy.room_moderator)
        self.assertEqual(Role.VISITOR, policy.role)
        self.assertFalse(self.runtime.permissions.conversation(member, other).trusted_room)
        private = Conversation(QQ, "900", ChatKind.PRIVATE, member.subject, member.subject)
        self.assertIsNone(self.runtime.permissions.conversation(member, private))

        self.assertIn("已调整", await issue("/groupsettings cooldown 123"))
        self.assertEqual(123, self.gateway.chat_settings.read()["cooldowns"][room.storage_key])
        self.assertIn("群管理权限", await issue("/groupsettings cooldown 234", group=other.peer))
        self.assertNotIn(other.storage_key, self.gateway.chat_settings.read()["cooldowns"])
        self.assertIn("已保存", await issue("/naturalcommand off"))
        self.assertIn("只有主人", await issue("/naturalcommand global off"))
        self.assertIn("授权私聊", await issue("/globalpersona set 全局不应改变"))
        self.assertIn("Bot管理员", await issue("/blacklist add 38"))
        self.assertEqual(Role.VISITOR, self.ids.resolve_principal(member)[1])
        settings_event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender=member.subject,
                                     group=room.peer, parts=(At(room.bot),))
        settings_fence = self.gateway._group_settings_fence(
            self.runtime, convert(settings_event), policy, lambda: True)
        self.assertTrue(settings_fence())

        self.assertIn("已更新", await issue("/groupmode smart"))
        await issue(f"/whitelist trust remove {room.peer}", group="", actor=owner)
        self.assertIn("没有待确认", await issue("/confirm", group="", actor=owner))
        await issue(f"/whitelist trust add {room.peer}", group="", actor=owner)
        await issue("/confirm", group="", actor=owner)
        current = self.runtime.permissions.conversation(member, room)
        self.assertNotEqual(policy.trusted_room_revision, current.trusted_room_revision)
        self.assertFalse(settings_fence())
        self.assertIn("已有变化", await issue("/undo groupmode"))
        self.assertEqual("smart", self.runtime.permissions.conversation(member, room).mode)
        self.assertIn("已使用", await issue("/groupmode smart"))
        self.assertIn("没有待确认", await issue("/confirm"))
        self.assertEqual("smart", self.runtime.permissions.conversation(member, room).mode)

        self.ids.change_room_block(owner, room, member, blocked=True)
        self.assertIsNone(self.runtime.permissions.conversation(member, room))
        self.ids.change_room_admission(owner, room, grant=False)
        self.ids.change_room_admission(owner, room, grant=True)
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, room)[:2])
        await issue(f"/whitelist trust add {room.peer}", group="", actor=owner)
        self.ids.change_room_admission(owner, room, grant=False)
        self.ids.change_room_admission(owner, room, grant=True)
        self.assertIn("群准入或信任状态已变化", await issue("/confirm", group="", actor=owner))
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, room)[:2])

    async def test_owner_can_trust_current_whitelisted_qq_group_only_in_that_group(self):
        owner, admin, member = (Account(QQ, subject) for subject in ("31", "32", "33"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        for account, role in ((admin, Role.ADMIN), (member, Role.MEMBER)):
            self.ids.observe(account)
            self.ids.provision(owner, account, role)
        room, other, closed = (Conversation(QQ, "900", ChatKind.GROUP, peer, peer)
                               for peer in ("701", "702", "703"))
        for target in (room, other):
            self.ids.set_room(owner, target, "mention")

        async def post(text, *, target=room, actor=owner, mention=True):
            event = await self.event(actor, text, group=target.peer, mentions=(target.bot,) if mention else ())
            return event.sent

        request = "/whitelist trust add"
        self.assertEqual([], await post(request, target=closed))
        self.assertEqual([], await post(request, mention=False))
        self.assertIn("群号", (await self.event(owner, request)).sent[0])
        self.assertIn(request, (await post("/whitelist help"))[0])
        for actor in (member, admin):
            self.assertIn("主人", (await post(request, actor=actor))[0])
        self.assertIn("QQ 私聊", (await post(f"{request} {other.peer}"))[0])
        self.assertIn("没有待确认", (await post("/confirm"))[0])

        natural = await self.event(owner, "把这个群设置为可信群", group=room.peer, mentions=(room.bot,),
                                   proposal=("whitelist", "trust", "add", room.peer))
        self.assertIn("在本群 @机器人并发送 /confirm", natural.tool_result["receipt"])
        self.assertFalse(self.runtime.permissions.conversation(member, room).trusted_room)
        self.assertIn("已取消", (await post("/cancel"))[0])

        self.assertIn("在本群 @机器人并发送 /confirm", (await post(request))[0])
        self.assertEqual([], await post("/confirm", mention=False))
        self.assertIn("没有待确认", (await post("/confirm", target=other))[0])
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])
        await self.event(owner, "我确认信任这个群", group=room.peer, mentions=(room.bot,), proposal=("confirm",))
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, room)[:2])

        self.ids.change_room_admission(owner, room, grant=False)
        self.ids.change_room_admission(owner, room, grant=True)
        self.assertIn("群准入或信任状态已变化", (await post("/confirm"))[0])
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, room)[:2])

        self.assertIn("90 秒", (await post(request))[0])
        self.assertIn("设为可信", (await post("/confirm"))[0])
        self.assertTrue(self.runtime.permissions.conversation(member, room).trusted_room)
        self.assertFalse(self.runtime.permissions.conversation(member, other).trusted_room)
        self.assertEqual((False, None), self.ids.trusted_room_status(owner, closed)[:2])
        self.ids.set_room(owner, other, "smart")
        self.assertIn("在本群发送 /confirm", (await post(request, target=other, mention=False))[0])
        self.assertIn("设为可信", (await post("/confirm", target=other, mention=False))[0])
        self.assertTrue(self.runtime.permissions.conversation(member, other).trusted_room)

        remove = "/whitelist trust remove"
        self.assertIn(remove, (await post("/whitelist help"))[0])
        private_help = (await self.event(owner, "/whitelist help")).sent[0]
        self.assertIn(remove, private_help)
        self.assertIn(request, private_help)
        for actor in (member, admin):
            self.assertIn("主人", (await post(remove, actor=actor))[0])
        self.assertIn("QQ 私聊", (await post(f"{remove} {other.peer}"))[0])
        self.assertIn("没有待确认", (await post("/confirm"))[0])
        self.assertIn("已更新", (await post("/groupmode smart", actor=member))[0])
        self.assertIn("保留群白名单", (await post(remove))[0])
        self.assertIn("没有待确认", (await post("/confirm", target=other))[0])
        self.assertFalse(self.runtime.permissions.conversation(member, room).trusted_room)
        self.assertIn("没有待确认", (await post("/confirm"))[0])
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, room)[:2])
        self.assertIn("已有变化", (await post("/undo groupmode", actor=member))[0])
        self.assertIn("无权", (await post("/groupmode smart", actor=member))[0])
        self.assertEqual("smart", self.runtime.permissions.conversation(member, room).mode)
        self.assertIn("保留群白名单", (await post(f"{remove} {other.peer}", target=other, mention=False))[0])
        self.assertIn("没有待确认", (await post("/confirm", target=other, mention=False))[0])
        self.assertEqual((True, None), self.ids.trusted_room_status(owner, other)[:2])
        self.assertEqual("smart", self.runtime.permissions.conversation(member, other).mode)

    async def test_owner_opens_current_group_and_visitors_chat_until_blacklisted(self):
        owner, visitor = (Account(self.providers[0], subject) for subject in ("31", "ou_visitor"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        async def group(account, text, *mentions):
            return await self.event(account, text, group="oc_team", mentions=("900", *mentions))

        self.assertEqual((await group(visitor, "hello")).sent, [])
        self.assertIn("已更新群准入", (await group(owner, "/whitelist add")).sent[0])
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])
        self.assertIn("没有待确认", (await group(owner, "/confirm")).sent[0])
        self.assertEqual((await group(visitor, "hello")).sent, ["response"])
        self.assertIn("访客", (await group(visitor, "/role")).sent[0])
        self.assertIn("已更新", (await group(owner, "/blacklist add", visitor.subject)).sent[0])
        self.assertEqual((await group(visitor, "hello")).sent, [])
        self.assertIn("已更新", (await group(owner, "/blacklist remove", visitor.subject)).sent[0])
        self.assertIn("/blacklist", (await group(owner, "/role add ou_visitor")).sent[0])
        self.assertEqual((await group(visitor, "hello")).sent, ["response"])
        await group(owner, "/whitelist remove")
        self.assertIn("已更新群准入", (await self.event(owner, "/whitelist add oc_other")).sent[0])
        self.assertEqual((await group(owner, "/confirm")).sent, [])
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])

    async def bind(self, actor, target):
        reply = await self.event(actor, "/invite")
        token = reply.sent[0].split()[-1]
        self.assertIn("已完成", (await self.event(target, "/link " + token)).sent[0])
        return token

    async def test_non_qq_owner_and_transitive_bindings_recover_across_providers(self):
        owner, qq, third = (Account(address, "31") for address in self.providers)
        issued = await self.event(owner, "/owner")
        code = issued.sent[0].split()[-1]
        self.assertIn("未完成", (await self.event(qq, "/owner " + code)).sent[0])
        self.assertEqual((await self.event(owner, "/owner " + code, group="123")).sent, [])
        self.assertIn("已完成", (await self.event(owner, "/owner " + code)).sent[0])
        principal = self.ids.principal_id(owner)
        UUID(principal)
        self.assertIn("未完成", (await self.event(owner, "/owner " + code)).sent[0])
        await self.bind(owner, qq)
        lark_help = (await self.event(owner, "/help")).sent[0]
        self.assertEqual(lark_help, (await self.event(qq, "/help")).sent[0])
        self.assertIn("【系统】/help — 查看指令", lark_help)
        whitelist_help = (await self.event(owner, "/help whitelist")).sent[0]
        self.assertIn("\n/whitelist add [群号] — ", whitelist_help)
        self.assertIn("\n/whitelist remove [群号] — ", whitelist_help)
        self.assertEqual(whitelist_help, (await self.event(owner, "/whitelist help")).sent[0])
        token = await self.bind(qq, third)
        self.assertIn("未完成", (await self.event(third, "/link " + token)).sent[0])
        for account in (owner, qq, third):
            self.assertEqual(self.ids.resolve(account), (principal, Role.OWNER))
        captured = await self.event(owner, "我最喜欢观赏鲸鱼")
        await self.wait_for_memory(owner, "观赏鲸鱼")
        scope = self.gateway.memory_bridge.scope(convert(captured).conversation, principal)
        point, = [item for item in self.gateway.memory_bridge.runtime.backend.scan(scope.namespace)
                  if "观赏鲸鱼" in item["memory"]]
        point.update(score=.80, score_details={"semantic_score": .80})
        self.assertIn("观赏鲸鱼", (await self.event(qq, "鲸鱼")).recalled)
        room = Conversation(qq.provider, "900", ChatKind.GROUP, "123", "123")
        self.ids.set_room(owner, room, "open", [qq])
        self.assertNotIn("观赏鲸鱼", (await self.event(qq, "鲸鱼", group="123")).recalled)
        self.ids.unlink(third, owner)
        self.assertEqual(self.ids.resolve(owner), (None, Role.VISITOR))
        self.assertEqual(self.ids.resolve(qq), (principal, Role.OWNER))

    async def test_pending_principal_transitive_binding_and_role_grant(self):
        owner = Account(self.providers[2], "31")
        code = self.ids.issue_owner_challenge(owner)
        self.assertIn("已完成", (await self.event(owner, "/owner " + code)).sent[0])
        alice, qq, third = (Account(address, "48") for address in self.providers)
        event = await self.event(alice, "你好")
        self.assertEqual(event.sent, [])
        principal, role = self.ids.resolve(alice)
        UUID(principal)
        self.assertEqual(role, Role.VISITOR)
        await self.bind(alice, qq)
        await self.bind(qq, third)
        self.assertEqual(self.ids.resolve(third), (principal, Role.VISITOR))
        self.ids.provision(owner, qq, Role.MEMBER)
        self.assertEqual(self.ids.resolve(alice), (principal, Role.MEMBER))
        self.assertEqual((await self.event(third, "你好")).sent, ["response"])
        other = Account(self.providers[0], "49")
        await self.event(other, "你好")
        previous = self.ids.principal_id(other)
        duplicate = self.ids.issue_platform_link(qq)
        self.assertIn("你已绑定该平台的账号", (await self.event(other, "/link " + duplicate)).sent[0])
        self.assertEqual(self.ids.principal_id(other), previous)
        self.ids.unlink(qq, alice)
        await self.bind(qq, other)
        self.assertEqual(self.ids.principal_id(other), principal)
        with closing(sqlite3.connect(self.ids.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM people WHERE id=?", (previous,)).fetchone())

    async def test_memory_pause_is_shared_only_by_the_same_principal_and_scope(self):
        owner = Account(self.providers[0], "31")
        code = self.ids.issue_owner_challenge(owner)
        await self.event(owner, "/owner " + code)
        qq = Account(QQ, "42")
        await self.bind(owner, qq)
        await self.event(owner, "我最喜欢观赏鲸鱼")
        self.assertIn("已暂停", (await self.event(qq, "/memory off")).sent[0])
        paused = await self.event(owner, "观赏鲸鱼")
        self.assertIn("长期记忆不可用或已暂停", paused.recalled)
        self.assertIn("已暂停", (await self.event(owner, "/memory status")).sent[0])
        room = Conversation(qq.provider, "900", ChatKind.GROUP, "123", "123")
        member = Account(QQ, "43")
        await self.event(member, "你好")
        self.ids.provision(owner, member, Role.MEMBER)
        self.ids.set_room(owner, room, "open", [qq, member])
        self.assertIn("没有操作", (await self.event(member, "/memory on", group="123")).sent[0])
        self.assertIn("已暂停", (await self.event(qq, "/memory status", group="123")).sent[0])
        self.assertIn("已开启", (await self.event(qq, "/memory on", group="123")).sent[0])
        self.assertIn("已暂停", (await self.event(owner, "/memory status")).sent[0])
        self.assertIn("已暂停", (await self.event(qq, "/memory off", group="123")).sent[0])
        self.assertIn("已开启", (await self.event(owner, "/memory on")).sent[0])
        self.assertIn("已暂停", (await self.event(qq, "/memory status", group="123")).sent[0])

    async def test_implicit_undo_does_not_skip_nonreversible_or_expired_changes(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        qq = Account(QQ, "42")
        await self.bind(owner, qq)
        await self.event(owner, "/persona set 保留规则")
        await self.event(owner, "/mode developer")
        self.assertIn("不可撤销", (await self.event(owner, "/undo")).sent[0])
        self.assertIn("保留规则", (await self.event(owner, "/persona list")).sent[0])
        await self.event(qq, "/persona edit 1 新规则")
        self.assertIn("新规则", (await self.event(qq, "/persona list")).sent[0])
        self.assertIn("已恢复", (await self.event(qq, "/undo")).sent[0])
        self.assertIn("不可撤销", (await self.event(qq, "/undo")).sent[0])

        await self.event(owner, "/persona edit 1 继续保留")
        await self.event(owner, "/naturalcommand off")
        config = self.gateway.chat_settings.read()
        self.assertEqual(config["setting_undo"][-1]["command"], "naturalcommand")
        config["setting_undo"][-1]["expires"] = 0
        self.gateway.chat_settings.save(config)
        self.assertIn("过期", (await self.event(owner, "/undo")).sent[0])
        self.assertIn("继续保留", (await self.event(owner, "/persona list")).sent[0])
        self.assertIn("已恢复", (await self.event(owner, "/undo persona")).sent[0])

    async def test_persona_shared_by_principal_and_stale_undo_is_rejected(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        qq = Account(QQ, "42")
        await self.bind(owner, qq)

        await self.event(owner, "/persona set 先说结论")
        self.assertIn("先说结论", (await self.event(qq, "/persona list")).sent[0])
        await self.event(qq, "/persona edit 1 解释过程")
        self.assertIn("人格已被更新", (await self.event(owner, "/persona undo")).sent[0])
        self.assertIn("已恢复", (await self.event(qq, "/undo")).sent[0])
        self.assertIn("先说结论", (await self.event(owner, "/persona list")).sent[0])
        self.ids.unlink(owner, qq)
        self.assertEqual((await self.event(qq, "/persona set 未授权修改")).sent, [])
        self.assertIn("先说结论", (await self.event(owner, "/persona list")).sent[0])

    async def test_file_preprocessing_reaches_same_downstream_on_bound_providers(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        qq = Account(QQ, "42")
        await self.bind(owner, qq)
        results = []

        class File:
            name = "fixture.txt"
            file_ = "materialized.txt"

            @property
            def file(self):
                raise AssertionError("Conversion must not resolve a native attachment")

        class Plain:
            def __init__(self, text):
                self.text = text

        components = SimpleNamespace(Plain=Plain)

        async def upload(event, context, allowed):
            self.assertTrue(allowed())
            self.assertIsInstance(event.get_extra("_ffa_document_parts")[0], File)

        with patch.dict(sys.modules, {"astrbot.api.message_components": components}), patch(
            "fat_fish.gateway.platform_gateway.upload_attachments", upload
        ):
            for account in (owner, qq):
                address = account.provider
                native = NativeEvent("aiocqhttp" if address == QQ else address.platform,
                                     address.instance, sender=account.subject, parts=[File()])

                async def downstream():
                    results.append((native.message_str, native.get_messages()[0].text))

                await self.gateway.run(native, downstream)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])

    async def test_main_structured_persona_intent_reaches_shared_handler(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        result = await self.event(owner, "把人格设为先说结论 再解释",
                                  proposal=("persona", "set", "先说结论 再解释"))
        self.assertIn("已保存", result.sent[0])
        self.assertIn("先说结论 再解释", (await self.event(owner, "/persona list")).sent[0])
        history = (await self.event(owner, "/history all")).sent[0]
        self.assertIn("persona set：", history)
        self.assertIn("persona list：", history)
        self.assertNotIn("先说结论", history)

    async def test_market_rechecks_keep_owner_scope_and_observe_revocation(self):
        import json
        from fat_fish.permissions.native_plugins import command_allowed, grants

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        inventory = self.gateway.path.with_name("plugin-inventory.json")
        tools = inventory.with_name("plugin-owner-tools.json")
        inventory.write_text(json.dumps({"schema": 1, "plugins": {
            "catalog": {"sha256": "a" * 64, "tools": ["inspect_catalog"]},
            "notes": {"sha256": "b" * 64},
        }}))
        self.enterContext(patch("fat_fish.permissions.native_plugins.active_plugins",
                                return_value={"catalog", "notes"}))
        for i, digest in enumerate(("a" * 64, "c" * 64, None)):
            tools.write_text(json.dumps({"catalog": digest} if digest else {}))
            event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject,
                                text="/notes", ident=str(880 + i))

            async def native():
                self.assertTrue(command_allowed(event, "notes"))
                self.assertEqual(grants(event)["catalog"].get("tools"), ["inspect_catalog"] if not i else None)
                authorized = event.get_extra("_ffa_platform_authorize")
                self.assertTrue(authorized())
                if not i:
                    tools.write_text("{}")
                    self.assertFalse(authorized())
                    self.assertEqual(grants(event), {})

            dispatch = AsyncMock(side_effect=native)
            await self.gateway.run(event, dispatch)
            dispatch.assert_awaited_once()

    async def test_unregistered_command_help_reaches_native_dispatch_with_original_text_and_grants(self):
        from fat_fish.permissions.native_plugins import command_allowed

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        room = Conversation(QQ, "900", ChatKind.GROUP, "123", "123")
        self.ids.set_room(owner, room, "smart", [owner])
        self.enterContext(patch("fat_fish.permissions.native_plugins.active_plugins", return_value={"example"}))
        self.enterContext(patch("fat_fish.permissions.native_plugins.load_grants",
                                return_value={"example": {"commands": True}}))
        cases = (("/sample_lookup help", "", (), True),
                 ("/OtherPlugin  help", "123", ("900",), True),
                 ("/sample_lookup help", "123", (), False),
                 ("/sample_lookup nested help", "", (), True),
                 ("/unregistered", "", (), True))
        for index, (text, group, mentions, fallback) in enumerate(cases):
            event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, text=text,
                                group=group, ident=str(index + 501), parts=[At(x) for x in mentions])

            async def native():
                self.assertFalse(event.stopped)
                self.assertEqual(event.message_str, text)
                self.assertEqual(event.get_extra("_ffa_native_command_fallback", False), fallback)
                self.assertTrue(command_allowed(event, "example"))
                self.assertFalse(command_allowed(event, "unauthorized"))
                if fallback:
                    await event.send("native")
                else:
                    self.assertTrue(event.get_extra("_ffa_native_command_only"))

            dispatch = AsyncMock(side_effect=native)
            await self.gateway.run(event, dispatch)
            dispatch.assert_awaited_once()
            self.assertEqual(event.sent, ["native"] if fallback else [])
        event = NativeEvent("aiocqhttp", QQ.instance, sender=owner.subject, text="/unknown_probe", ident="599")

        async def missing():
            event.set_extra("_ffa_native_command_missing", True)
            event.stop_event()

        await self.gateway.run(event, missing)
        self.assertEqual(len(event.sent), 1)
        self.assertTrue(event.sent[0].startswith("【系统】当前会话没有此指令"))
        for text in ("/owner help", "/webresearch help", "/help sample_lookup"):
            event = await self.event(owner, text)
            self.assertFalse(event.get_extra("_ffa_native_command_fallback"))
            self.assertTrue(event.stopped)
            self.assertTrue(event.sent[0].startswith("【系统】"))

    async def test_registered_command_reaches_help_and_natural_dispatch_with_authorization(self):
        from unittest.mock import AsyncMock

        owner, member = (Account(self.providers[0], subject) for subject in ("31", "32"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        handler = AsyncMock(return_value="已执行扩展")
        self.gateway.commands.register("sample", routes={"show": {1}}, help="/sample show",
                                       authorize=self.runtime.permissions.is_global_admin, handle=handler)
        self.assertEqual((await self.event(owner, "/help sample")).sent, ["【系统】/sample show"])
        self.assertEqual((await self.event(owner, "/sample help")).sent, ["【系统】/sample show"])
        denied = await self.event(member, "/sample help")
        self.assertTrue(denied.stopped)
        self.assertFalse(denied.get_extra("_ffa_native_command_fallback"))
        self.assertNotIn("/sample show", denied.sent[0])
        self.assertEqual((await self.event(member, "请查询扩展状态", proposal=("sample", "show"))).sent,
                         ["【系统】当前会话权限不足。"])
        handler.assert_not_awaited()
        self.assertEqual((await self.event(owner, "请查询扩展状态", proposal=("sample", "show"))).sent,
                         ["【系统】已执行扩展"])
        command, admission, _ = handler.await_args.args
        self.assertEqual((command.name, command.args), ("sample", ("show",)))
        self.assertEqual(admission.role, Role.OWNER)

    async def test_natural_administration_immediate_settings_and_confirmed_grants(self):
        from unittest.mock import AsyncMock

        owner, member = (Account(self.providers[0], subject) for subject in ("31", "32"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(member)
        self.ids.provision(owner, member, Role.MEMBER)
        room = Conversation(owner.provider, "900", ChatKind.GROUP, "123", "123")

        async def natural(account, text, command, *args):
            return (await self.event(account, text, proposal=(command, *args))).sent[0]

        self.assertIn("群开放范围", await natural(member, "开放群123", "whitelist", "add", "123"))
        self.assertIn("已更新", await natural(owner, "开放群123", "whitelist", "add", "123"))
        self.assertIsNotNone(self.runtime.permissions.conversation(owner, room))
        self.assertIn("已撤销", await natural(owner, "撤销白名单", "undo", "whitelist"))
        self.assertIn("没有待确认", await natural(owner, "确定", "confirm"))
        await natural(owner, "开放群123", "whitelist", "add", "123")
        self.assertIn("没有待确认", await natural(owner, "确定", "confirm"))
        self.assertEqual(self.runtime.permissions.conversation(owner, room).mode, "mention")
        self.assertEqual(await natural(owner, "把那个群改一下", "clarify"), "response")
        self.assertIn("关闭", await natural(owner, "关闭自然语言管理", "naturalcommand", "off"))
        self.assertFalse(self.gateway.chat_settings.read()["naturalcommand"][self.ids.principal_id(owner)])
        self.assertEqual((await self.event(owner, "开放群456")).sent, ["response"])
        self.assertIn("已撤销", (await self.event(owner, "/undo naturalcommand")).sent[0])
        self.assertNotIn(self.ids.principal_id(owner), self.gateway.chat_settings.read()["naturalcommand"])
        self.assertIn("whitelist", (await self.event(owner, "/help whitelist")).sent[0])
        self.assertIn("/confirm", await natural(owner, "授予32全局管理员权限", "globaladmin", "add", "32"))
        self.assertEqual(self.ids.resolve(member)[1], Role.MEMBER)
        await natural(owner, "确定", "confirm")
        self.assertEqual(self.ids.resolve(member)[1], Role.ADMIN)
        self.assertIn("已撤销", await natural(owner, "撤销全局管理员授权", "undo", "globaladmin"))
        self.assertEqual(self.ids.resolve(member)[1], Role.MEMBER)
        await natural(owner, "确定", "confirm")
        self.assertEqual(self.ids.resolve(member)[1], Role.MEMBER)
        clock = 1000
        self.gateway.pending.clock = lambda: clock
        await natural(owner, "关闭群123", "whitelist", "remove", "123")
        clock += 90
        self.assertIn("没有待确认", await natural(owner, "确定", "confirm"))
        self.assertIsNone(self.runtime.permissions.conversation(owner, room))
        self.assertIn("已更新群准入", (await self.event(owner, "/history all")).sent[0])

    async def test_main_private_scoped_role_requires_confirmation(self):
        from unittest.mock import AsyncMock

        owner, target = (Account(self.providers[0], subject) for subject in ("31", "32"))
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        self.ids.observe(target)
        self.ids.provision(owner, target, Role.MEMBER)
        room = Conversation(owner.provider, "900", ChatKind.GROUP, "123", "123")
        self.ids.set_room(owner, room, "mention", [owner])
        started = await self.event(owner, "把账号 32 设成群 123 的管理员",
                                   proposal=("role", "add", "32", "123"))
        self.assertIn("确认群管理员", started.sent[0])
        self.assertFalse(self.ids.conversation_permissions(target, room)[-1])
        confirmed = await self.event(owner, "确定执行", proposal=("confirm",))
        self.assertIn("已授予 32", confirmed.sent[0])
        self.assertTrue(self.ids.conversation_permissions(target, room)[-1])
        self.assertIn("32", (await self.event(owner, "/role list 123")).sent[0])
        self.assertIn("1 个群", (await self.event(owner, "/role remove 32 all")).sent[0])
        self.assertFalse(self.ids.conversation_permissions(target, room)[-1])
        request = await self.event(owner, "/role add 32 123")
        self.assertIn("权限没有变更", (await self.event(owner, "/role undo")).sent[0])
        self.assertIn("没有待确认", (await self.event(owner, "/confirm")).sent[0])
        await self.event(owner, "/role add 32 123")
        self.assertIn("已授予", (await self.event(owner, "/confirm")).sent[0])
        self.assertIn("已撤销", (await self.event(owner, "/role undo")).sent[0])
        self.assertFalse(self.ids.conversation_permissions(target, room)[-1])
        await self.event(owner, "/role add 32 123")
        await self.event(owner, "/confirm")
        self.ids.change_room_mode(owner, room, "smart")
        self.assertIn("权限配置已有变化", (await self.event(owner, "/role undo")).sent[0])
        self.assertTrue(self.ids.conversation_permissions(target, room)[-1])

    async def _install_native_qq_fixture(self):
        from unittest.mock import AsyncMock
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.communication.registry import ProviderContext

        await self.runtime.disable(QQ)
        del self.runtime.connections[QQ]
        bot = SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 31}]))
        adapter = SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp"),
                                  handle_msg=AsyncMock(), get_client=lambda: bot)
        context = ProviderContext(lambda: adapter, AsyncMock(), self.gateway.path.parent,
                                  self.gateway.retract, self.gateway.memory_bridge.retraction_source)
        provider = OneBotCommunication(QQ, "900", context)
        self.runtime.register(provider)
        self.assertTrue(await self.runtime.enable(QQ))
        return adapter, bot

    async def test_qq_group_temporary_friend_notice_uses_source_and_skips_model(self):
        from unittest.mock import AsyncMock

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        _, bot = await self._install_native_qq_fixture()
        bot.call_action.side_effect = [[{"user_id": 31}], {"message_id": -44}, [{"user_id": 31}]]
        raw = {"post_type": "message", "message_type": "private", "sub_type": "group",
               "self_id": 900, "user_id": 32, "sender": {"user_id": 32, "group_id": 701}}
        event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="32", ident="-42", raw=raw)
        event.bot = bot
        model = AsyncMock()
        await self.gateway.run(event, model)
        await self.gateway.run(event, model)
        model.assert_not_awaited()
        sends = [call for call in bot.call_action.await_args_list if call.args == ("send_private_msg",)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].kwargs["group_id"], 701)
        self.assertEqual(sends[0].kwargs["user_id"], 32)
        self.assertIn("主人 QQ：31", sends[0].kwargs["message"][0]["data"]["text"])

    async def test_qq_native_recall_cancels_reply_erases_memory_and_survives_restart(self):
        from unittest.mock import AsyncMock

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        native, bot = await self._install_native_qq_fixture()
        event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", ident="-42",
                            text="我喜欢桂花茶")
        event.bot = bot
        ready = asyncio.Event()

        async def answer():
            ready.set()
            await asyncio.sleep(10)
            await event.send("reply")

        task = asyncio.create_task(self.gateway.run(event, answer))
        async with asyncio.timeout(8):
            await ready.wait()
            message = convert(event)
            raw_history = SimpleNamespace(role="user", content="Exact formatted prompt")
            event.get_extra("_ffa_filter_recalled_history")([raw_history])
            recall = {"post_type": "notice", "notice_type": "friend_recall", "self_id": 900,
                      "user_id": 31, "message_id": -42}
            await native.handle_msg(SimpleNamespace(raw_message=dict(recall, self_id=901)))
            self.assertFalse(task.done())
            await native.handle_msg(SimpleNamespace(raw_message=recall))
            await task
        self.assertEqual(event.sent, [])
        probe = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", ident="-43", text="回忆茶的偏好")
        probe.bot = bot
        await self.gateway.run(probe, AsyncMock())
        scope = self.gateway.memory_bridge.scope(message.conversation, self.ids.principal_id(owner))
        self.assertEqual(await self.gateway.memory_bridge.runtime.recall("桂花茶", (scope,)), [])

        await self.runtime.disable(QQ)
        native, bot = await self._install_native_qq_fixture()
        await native.handle_msg(SimpleNamespace(raw_message=recall))
        provider = self.runtime.connections[QQ].provider
        self.assertTrue(provider.is_recalled(message))
        self.assertFalse(provider.track_inbound(event, message))
        response = SimpleNamespace(role="assistant", content="Derived answer")
        valid = SimpleNamespace(role="user", content="A different next request")
        self.assertEqual(provider.filter_recalled_history(message.conversation, (), [raw_history, response, valid]),
                         [valid])
        replay = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", ident="-42")
        replay.bot = bot
        model = AsyncMock()
        await self.gateway.run(replay, model)
        model.assert_not_awaited()

    async def test_qq_group_recall_clears_context_only_for_matching_group_and_author(self):
        from unittest.mock import AsyncMock

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        native, bot = await self._install_native_qq_fixture()
        event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", group="701",
                            ident="-42", text="原群消息", parts=[At("900")])
        event.bot = bot
        message = convert(event)
        self.ids.set_room(owner, message.conversation, "mention")
        await self.gateway.run(event, AsyncMock())
        cache_key = (message.conversation.storage_key, 0)
        self.assertIn(cache_key, self.gateway.participation.rooms)
        recall = {"post_type": "notice", "notice_type": "group_recall", "self_id": 900,
                  "group_id": 701, "user_id": 31, "operator_id": 33, "message_id": -42}
        provider = self.runtime.connections[QQ].provider
        await native.handle_msg(SimpleNamespace(raw_message=dict(recall, group_id=702)))
        await native.handle_msg(SimpleNamespace(raw_message=dict(recall, user_id=32)))
        self.assertFalse(provider.is_recalled(message))
        self.assertIn(cache_key, self.gateway.participation.rooms)
        await native.handle_msg(SimpleNamespace(raw_message=recall))
        self.assertTrue(provider.is_recalled(message))
        self.assertNotIn(cache_key, self.gateway.participation.rooms)

    async def test_qq_recall_uses_published_scoped_evidence_after_provider_restart(self):
        from unittest.mock import AsyncMock

        owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        old_event = await self.event(owner, "我喜欢桂花茶", message_id="-91")
        await self.wait_for_memory(owner, "桂花茶")
        old_message = convert(old_event)
        notice = MessageRetraction(old_message.conversation, owner, old_message.message_id)
        self.assertTrue(await self.gateway.memory_bridge.retraction_source(notice))
        native, bot = await self._install_native_qq_fixture()
        raw = {"post_type": "notice", "notice_type": "friend_recall", "self_id": 900,
               "user_id": 31, "message_id": -91}
        await native.handle_msg(SimpleNamespace(raw_message=raw))
        self.assertTrue(self.runtime.connections[QQ].provider.is_recalled(old_message))
        bridge = self.gateway.memory_bridge
        scope = bridge.scope(old_message.conversation, self.ids.principal_id(owner))
        self.assertEqual(await bridge.runtime.recall("桂花茶", (scope,)), [])

    async def test_verified_retraction_erases_memory_once(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        event = await self.event(owner, "我喜欢桂花茶")
        message = convert(event)
        notice = MessageRetraction(message.conversation, owner, message.message_id)
        provider = self.runtime.connections[owner.provider].provider
        with self.assertRaises(NotImplementedError):
            await self.runtime.retract(notice)
        provider.capabilities |= {Capability.RETRACT}

        async def verify(_):
            return False

        provider.verify_retraction = verify
        with self.assertRaises(PermissionError):
            await self.runtime.retract(notice)

        async def verified(_):
            return True

        provider.verify_retraction = verified
        wrong = Account(owner.provider, "unverified")
        with self.assertRaisesRegex(ValueError, "Private peer mismatch"):
            await self.runtime.retract(MessageRetraction(message.conversation, wrong, message.message_id))
        self.assertTrue(await self.runtime.retract(notice))
        self.assertFalse(await self.runtime.retract(notice))
        probe = await self.event(owner, "回忆我喜欢的茶")
        self.assertNotIn("桂花茶", probe.recalled)

    async def test_early_native_retraction_blocks_late_evidence_across_restart(self):
        owner = Account(self.providers[0], "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        room = Conversation(owner.provider, "900", ChatKind.PRIVATE, owner.subject, owner.subject)
        native = (room, owner.subject, "late")
        with self.assertRaises(NotImplementedError):
            await self.gateway.retract(owner.provider, native)
        slot = self.runtime.connections[owner.provider]
        await self.runtime.disable(owner.provider)
        slot.provider = RetractionProvider(owner.provider)
        await self.runtime.enable(owner.provider)
        slot.provider.fail = True
        with self.assertRaises(PermissionError):
            await self.gateway.retract(owner.provider, native)
        slot.provider.fail = False
        self.assertTrue(await self.gateway.retract(owner.provider, native))

        await self.gateway.memory_bridge.runtime.close()
        restarted = PlatformGateway(private=self.gateway.path.parent)
        await self.start_memory(restarted)
        restarted.communication().register(RetractionProvider(owner.provider))
        await restarted.communication().enable(owner.provider)
        self.gateway = restarted
        self.assertFalse(await self.gateway.retract(owner.provider, native))
        late = await self.event(owner, "我喜欢桂花茶", message_id="late")
        self.assertNotIn("桂花茶", late.recalled)
        scope = self.gateway.memory_bridge.scope(room, self.ids.principal_id(owner))
        memory = self.gateway.memory_bridge.runtime
        self.assertFalse(await memory.owns_event(scope, self.gateway.memory_bridge.source_id(room, convert(late).event_id),
                                                self.ids.principal_id(owner)))
        await self.event(owner, "我喜欢桂花茶", message_id="unrelated")
        await self.wait_for_memory(owner, "桂花茶")

    async def test_expired_and_concurrent_invites_cannot_overwrite_bindings(self):
        owner = Account(self.providers[0], "31")
        self.ids.clock = lambda: 1000
        code = self.ids.issue_owner_challenge(owner)
        self.ids.confirm_owner_challenge(owner, code)
        user = Account(self.providers[0], "32")
        self.ids.observe(user)
        target = Account(QQ, "42")
        expired = self.ids.invite(user, user, target)
        self.ids.clock = lambda: 1300
        with self.assertRaises(PermissionError):
            self.ids.confirm(target, expired)
        codes = [self.ids.invite(actor, actor, target) for actor in (owner, user)]
        results = await asyncio.gather(*(asyncio.to_thread(self.ids.confirm, target, code)
                                       for code in codes), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, str) for result in results), 1)
        self.assertEqual(self.ids.principal_id(target), next(result for result in results if isinstance(result, str)))


class SharedMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_unhandled_media_is_rejected(self):
        from fat_fish.gateway.media_ingress import UnsupportedMedia, prepare_media

        event = NativeEvent(parts=[type("Music", (), {})()])
        with self.assertRaisesRegex(UnsupportedMedia, "暂不支持"):
            await prepare_media(event, lambda: True)

    def test_same_sender_media_isolated_by_provider_and_room_membership(self):
        from fat_fish.adapters.group_media import GroupMedia

        media = GroupMedia(clock=lambda: 1000)
        image = type("Image", (), {})()
        qq = NativeEvent(platform="aiocqhttp", group="123", parts=[image])
        qq_room = convert(qq).conversation.storage_key
        media.observe(qq, ("old",), mentioned=False, room=qq_room)
        lark = NativeEvent(group="123")
        media.observe(lark, ("old",), mentioned=True, room=convert(lark).conversation.storage_key)
        self.assertEqual(lark.parts, [])
        after_revocation = NativeEvent(platform="aiocqhttp", group="123")
        media.observe(after_revocation, ("changed",), mentioned=True, room=qq_room)
        self.assertEqual(after_revocation.parts, [])

    async def test_inline_forward_reaches_shared_components(self):
        from fat_fish.gateway.media_ingress import prepare_media
        from fat_fish.integrations.forwards import ForwardReader

        class Plain:
            def __init__(self, text):
                self.text = text

        class Node:
            uin = "42"
            name = "fixture-speaker"
            time = 123
            content = [Plain("转发内容")]

        components = SimpleNamespace(Image=object, Plain=Plain)
        rendered = []
        with patch.dict(sys.modules, {"astrbot.api.message_components": components}):
            for platform in ("aiocqhttp", "lark"):
                event = NativeEvent(platform=platform, parts=[Node()])
                await prepare_media(event, lambda: True, forward_reader=ForwardReader(),
                                    author_allowed=lambda account: account == "42")
                self.assertIsInstance(event.get_messages()[0], Plain)
                self.assertIn("转发内容", event.get_messages()[0].text)
                self.assertIn("fixture-speaker", event.get_messages()[0].text)
                rendered.append(event.get_messages()[0].text)
        self.assertEqual(rendered[0], rendered[1])

    async def test_local_attachment_is_restricted_to_native_temporary_storage(self):
        from fat_fish.integrations.text_files import read_materialized

        with tempfile.TemporaryDirectory() as directory:
            native = Path(directory) / "native"
            native.mkdir()
            allowed = native / "sample.txt"
            allowed.write_bytes(b"fixture")
            outside = Path(directory) / "external.txt"
            outside.write_bytes(b"private fixture")
            self.assertEqual(read_materialized(allowed, native, 64), b"fixture")
            with self.assertRaises(ValueError):
                read_materialized(outside, native, 64)


class PersonaScopeTests(unittest.TestCase):
    def test_preference_undo_checks_current_revision(self):
        from fat_fish.permissions.service import Admission, PermissionService
        from fat_fish.persona.chat_settings import ChatSettings

        with tempfile.TemporaryDirectory() as directory:
            settings = ChatSettings(Path(directory) / "settings.json")
            first = Admission("first", Role.ADMIN, "smart", True)
            second = Admission("second", Role.ADMIN, "smart", True)
            permissions = PermissionService(None)

            def command(text, actor):
                event = NativeEvent(group="123", text=text)
                message = convert(event)
                if text == "/undo webresearch":
                    return settings.undo_preference("webresearch", message, actor, permissions, lambda: True)
                return settings.command(event, message, actor, permissions, lambda: True)

            self.assertIn("全局联网搜索已关闭", command("/webresearch on", first))
            self.assertIn("开启", command("/webresearch global on", first))
            self.assertIn("关闭", command("/webresearch off", first))
            self.assertIn("开启", command("/webresearch on", second))
            self.assertIn("未覆盖", command("/undo webresearch", first))
            self.assertIn("已撤销", command("/undo webresearch", second))
            self.assertIn("未覆盖", command("/undo webresearch", first))

    def test_token_features_gate_private_group_and_global_changes(self):
        from fat_fish.permissions.service import Admission, PermissionService
        from fat_fish.persona.chat_settings import ChatSettings, feature_enabled

        with tempfile.TemporaryDirectory() as directory:
            settings = ChatSettings(Path(directory) / "settings.json")
            member = Admission("member", Role.MEMBER, "mention")
            moderator = Admission("moderator", Role.MEMBER, "mention", True)
            admin = Admission("admin", Role.ADMIN, "mention")

            def command(text, actor, group=""):
                event = NativeEvent(group=group, text=text)
                return settings.command(event, convert(event), actor, PermissionService(None), lambda: True)

            for name in ("webresearch", "naturalcommand"):
                self.assertIn("已关闭", command(f"/{name} on", member))
                self.assertIn("只有主人", command(f"/{name} global on", moderator, "group"))
                self.assertIn("已开启全局", command(f"/{name} global on", admin, "group"))
                self.assertIn("群管理权限", command(f"/{name} off", member, "group"))
                self.assertIn("关闭", command(f"/{name} off", moderator, "group"))
                self.assertIn("开启", command(f"/{name} on", member))
                self.assertTrue(feature_enabled(settings.read(), name, member.principal_id))
                self.assertIn("已关闭全局", command(f"/{name} global off", admin))
                self.assertFalse(feature_enabled(settings.read(), name, member.principal_id))

    def test_concurrent_persona_edits_preserve_newer_revision(self):
        from concurrent.futures import ThreadPoolExecutor
        from fat_fish.permissions.service import Admission, PermissionService
        from fat_fish.persona.chat_settings import ChatSettings

        with tempfile.TemporaryDirectory() as directory:
            settings = ChatSettings(Path(directory) / "persona.json")
            admission = Admission("principal", Role.MEMBER, "open")

            def change(index):
                event = NativeEvent(text=f"/persona add 并发条目{index}")
                return settings.command(event, convert(event), admission, PermissionService(None), lambda: True)

            with ThreadPoolExecutor(max_workers=4) as workers:
                self.assertTrue(all("已保存" in reply for reply in workers.map(change, range(8))))
            entry = settings.read()["persona_entries"]["private:principal"]
            self.assertEqual(entry["revision"], 8)
            self.assertEqual({text for _, text in entry["rows"]}, {f"并发条目{index}" for index in range(8)})

    def test_global_private_and_group_persona_lifecycle(self):
        from fat_fish.permissions.service import Admission, PermissionService
        from fat_fish.persona.chat_settings import ChatSettings

        with tempfile.TemporaryDirectory() as directory:
            settings = ChatSettings(Path(directory) / "persona.json")
            permissions = PermissionService(None)
            owner = Admission("owner-principal", Role.OWNER, "open", True)
            member = Admission("member-principal", Role.MEMBER, "open")

            def command(text, admission=owner, group="", authorized=True):
                event = NativeEvent(group=group, text=text)
                return settings.command(event, convert(event), admission, permissions, lambda: authorized)

            self.assertIn("请在授权私聊", command("/globalpersona add 全局", member))
            self.assertIn("需要本群管理权限", command("/persona add 未授权", member, "123"))
            for prefix, group in (("/globalpersona", ""), ("/persona", ""), ("/persona", "123")):
                self.assertIn("已保存", command(prefix + " add 初始内容", group=group))
                self.assertIn("初始内容", command(prefix + " list", group=group))
                self.assertIn("已保存", command(prefix + " edit 1 编辑内容", group=group))
                self.assertIn("已保存", command(prefix + " remove 1", group=group))
                self.assertIn("已恢复", command(prefix + " undo", group=group))
                self.assertIn("编辑内容", command(prefix + " list", group=group))
                self.assertIn("已保存", command(prefix + " reset", group=group))
                with patch("fat_fish.persona.chat_settings.time", return_value=float("inf")):
                    self.assertIn("没有可撤销", command(prefix + " undo", group=group))

            command("/persona add 第一群", group="123")
            command("/persona add 第二群", group="456")
            self.assertNotIn("第一群", command("/persona list", group="456"))
            command("/persona add 个人内容")
            self.assertNotIn("个人内容", command("/persona list", member))
            self.assertIn("授权已变化", command("/persona reset", authorized=False))


class ParticipationTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_mode_requires_current_moderator_confirmation(self):
        from fat_fish.permissions.service import Admission, PermissionService

        gateway = PlatformGateway(private=Path("."))
        message = convert(NativeEvent(group="123"))
        admission = Admission("principal", Role.MEMBER, "mention", True)
        change_mode = Mock(side_effect=PermissionError)
        runtime = SimpleNamespace(identities=SimpleNamespace(change_room_mode=change_mode),
                                  permissions=PermissionService(None))
        actor = (admission.principal_id, message.sender.storage_key)
        scope = message.conversation.storage_key
        gateway.pending.issue(actor, scope, "groupmode", ("smart",))
        outcome = await gateway._role_command(runtime, message, admission, ["/confirm"], None)
        self.assertIn("本群管理员", outcome)
        change_mode.assert_called_once_with(message.sender, message.conversation, "smart")
        self.assertIsNone(gateway.pending.peek(actor, scope))

    async def test_existing_participation_decisions_and_budgets(self):
        from fat_fish.participation.participation import Participation

        clock = 1000
        participation = Participation(clock=lambda: clock)
        room = participation.capture("room", 0, "群友一", "你怎么看这个问题？")
        evaluate = unittest.mock.AsyncMock(return_value={"should_reply": False})
        provider = object()
        with patch.object(participation.decision, "evaluate", evaluate), patch(
            "fat_fish.participation.participation.asyncio.sleep", new_callable=unittest.mock.AsyncMock,
        ):
            self.assertIsNone(await participation.choose("room", 0, provider=provider))
            self.assertEqual(room["reason"], "judge_no")
            clock += 15
            self.assertIsNone(await participation.choose("room", 0, provider=provider))
            self.assertEqual(room["reason"], "judge_interval")
            clock += 1
            evaluate.return_value = {"should_reply": True}
            self.assertTrue(await participation.choose("room", 0, provider=provider))
            self.assertIsNone(await participation.choose("room", 0, provider=provider))
            self.assertEqual(room["reason"], "cooldown")

            participation.capture("room", 0, "__bot__", "我的回答")
            room["reply_to"] = "群友一"
            participation.capture("room", 0, "群友一", "我刚才问的是什么")
            clock += 3
            evaluate.reset_mock()
            self.assertTrue(await participation.choose("room", 0, provider=provider))
            evaluate.assert_not_awaited()

            room["sent"].extend([clock] * 12)
            self.assertIsNone(await participation.choose("room", 0, provider=provider))
            self.assertEqual(room["reason"], "hourly_limit")
            clock += 3601
            participation.capture("room", 0, "群友一", "大家怎么看")
            evaluate.side_effect = RuntimeError("fixture")
            self.assertIsNone(await participation.choose("room", 0, provider=provider))
            self.assertEqual(room["reason"], "judge_error")

    async def test_membership_change_during_judge_discards_context(self):
        from fat_fish.permissions.service import Admission

        gateway = PlatformGateway(private=Path("."))
        address = ProviderId("lark", "office")
        room = Conversation(address, "900", ChatKind.GROUP, "123", "123")
        event = NativeEvent(group="123")
        message = convert(event)
        self.assertEqual(message.conversation, room)
        directory = SimpleNamespace(room_membership_signature=Mock(side_effect=[("before",), ("after",)]))
        gateway.runtime = SimpleNamespace(identities=directory)
        gateway.context = SimpleNamespace(get_using_provider_async=unittest.mock.AsyncMock(return_value=object()))
        with patch.object(gateway.participation, "choose", return_value="旧成员上下文"):
            self.assertFalse(await gateway._participate(message, Admission("principal", Role.MEMBER, "smart"), event))
        self.assertIsNone(event.get_extra("_ffa_canonical_group_context"))


class ProviderRegistryTests(unittest.IsolatedAsyncioTestCase):
    def test_retraction_capability_requires_conversion_and_verification(self):
        from fat_fish.communication.registry import ProviderDefinition

        address = ProviderId("lark", "office")
        valid = RetractionProvider(address)
        definition = SimpleNamespace(entrypoint=f"{__name__}:create_test_provider",
                                     capabilities=valid.capabilities - {Capability.RETRACT},
                                     verification_capabilities=frozenset(),
                                     platform_capabilities={"lark": frozenset({Capability.RETRACT})})
        with patch(f"{__name__}.create_test_provider", return_value=valid):
            self.assertIs(ProviderDefinition.create(definition, address, "900", {}, None), valid)
            with patch.object(valid, "verify_retraction", None):
                with self.assertRaisesRegex(ValueError, "retraction interface"):
                    ProviderDefinition.create(definition, address, "900", {}, None)

    async def test_discovered_instances_validate_config_and_isolate_start_failure(self):
        manifest = {
            "provider_id": "fixture", "name": "Fixture", "version": "1",
            "entrypoint": f"{__name__}:create_test_provider",
            "supported_platforms": ["synthetic"],
            "capabilities": ["text", "push"],
            "configuration_schema": {"fail": "bool"},
            "required_dependencies": [],
            "verification_capabilities": ["private-message"],
            "lifecycle_capabilities": ["start", "stop", "health"],
        }
        entry = SimpleNamespace(name="fixture", dist=SimpleNamespace(name="fixture-dist"),
                                load=Mock(return_value=lambda: manifest))
        untrusted = SimpleNamespace(name="forged", dist=SimpleNamespace(name="unknown-dist"), load=Mock())
        with tempfile.TemporaryDirectory() as tmp, patch(
            "fat_fish.communication.registry.entry_points", return_value=[entry, untrusted]
        ):
            gateway = PlatformGateway(private=Path(tmp))
            gateway.context = SimpleNamespace(get_platform_inst=lambda _: None)
            platform_gateway = gateway
            platform_gateway.registry.path.write_text(json.dumps({
                "schema": 2, "trusted_packages": ["fixture-dist"],
                "providers": [
                    {"provider": "fixture", "platform": "synthetic", "instance": name,
                     "bot": "900", "config": {"fail": fail}}
                    for name, fail in (("up", False), ("down", True), ("invalid", "false"))
                ],
            }))
            await platform_gateway.start_configured()
            runtime = platform_gateway.communication()
            up, down, invalid = (ProviderId("synthetic", name) for name in ("up", "down", "invalid"))
            untrusted.load.assert_not_called()
            self.assertNotIn(invalid, runtime.connections)
            self.assertEqual(await runtime.health(up), "running")
            self.assertEqual(await runtime.health(down), "unhealthy")
            runtime.connections[down].provider.fail = False
            self.assertTrue(await runtime.enable(down))
            await runtime.disable(up)
            self.assertEqual(await runtime.health(down), "running")
            self.assertEqual(await runtime.health(up), "disabled")
            provider = runtime.connections[down].provider
            with patch.object(provider, "stop", side_effect=ConnectionError("cleanup interrupted")):
                await platform_gateway.stop_configured()
                self.assertIs(platform_gateway.runtime, runtime)
                self.assertFalse(await runtime.enable(down))
                self.assertEqual(await runtime.health(down), "unhealthy")
            await platform_gateway.stop_configured()
            self.assertEqual(await runtime.health(down), "disabled")
            self.assertIsNone(platform_gateway.runtime)


class GatewayShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_waits_for_identity_cleanup_database_read(self):
        from threading import Event

        with tempfile.TemporaryDirectory() as tmp:
            gateway = PlatformGateway(private=Path(tmp))
            identities = gateway.communication().identities
            entered = asyncio.Event()
            release = Event()
            loop = asyncio.get_running_loop()

            def read_pending():
                with identities.transaction():
                    loop.call_soon_threadsafe(entered.set)
                    if not release.wait(5):
                        raise TimeoutError("Test did not release the identity database")
                return ()

            with patch.object(identities, "pending_principal_cleanup", side_effect=read_pending):
                await gateway.start_configured()
                await asyncio.wait_for(entered.wait(), timeout=5)
                stopping = asyncio.create_task(gateway.stop_configured())
                try:
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    self.assertFalse(gateway._identity_cleanup_runner.cancelled())
                    self.assertFalse(stopping.done())
                finally:
                    release.set()
                    await asyncio.wait_for(stopping, timeout=5)
            self.assertIsNone(gateway.runtime)

    async def test_active_native_pipeline_finishes_before_ledger_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = PlatformGateway(private=Path(tmp))
            entered = asyncio.Event()
            release = asyncio.Event()
            actions = []

            async def process(event, downstream):
                entered.set()
                await release.wait()
                actions.append("pipeline finished")

            async def stop_providers():
                actions.append("providers stopped")
                return True

            gateway._run_event = process
            gateway.runtime = SimpleNamespace(stop_all=stop_providers, seen=SimpleNamespace(
                close=lambda: actions.append("ledger closed")))
            event = NativeEvent()
            pipeline = asyncio.create_task(gateway.run(event, None))
            await entered.wait()
            shutting_down = asyncio.create_task(gateway.stop_configured())
            await asyncio.sleep(0)
            late = NativeEvent()
            await gateway.run(late, None)
            self.assertTrue(late.get_extra("_ffa_inbox_retry"))
            self.assertEqual(actions, [])
            release.set()
            await asyncio.gather(pipeline, shutting_down)
            self.assertEqual(actions, ["pipeline finished", "providers stopped", "ledger closed"])


class CommunicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        private = Path(tmp.name)
        self.private = private
        self.gateway = PlatformGateway(private=private)
        self.runtime = self.gateway.communication()
        self.ids = self.runtime.identities
        self.owner = Account(QQ, "31")
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        self.lark = ProviderId("lark", "office")
        self.second = ProviderId("synthetic", "other")
        self.providers = {address: VerifiedProvider(address) for address in (self.lark, self.second)}
        for address, provider in self.providers.items():
            self.runtime.register(provider)
            await self.runtime.enable(address)

    def provision(self, account, role):
        self.ids.observe(account)
        return self.ids.provision(self.owner, account, role)

    async def deliver(self, event):
        async def downstream():
            await event.send(event.plain_result("业务回复"))
        return await self.gateway.run(event, downstream)

    def test_media_envelope_preserves_same_components_across_platforms(self):
        parts = [
            type(kind, (), {})() for kind in ("Image", "Record", "File")
        ]
        for part, reference, mime in zip(parts, ("image.png", "voice.ogg", "notes.txt"),
                                         ("image/png", "audio/ogg", "text/plain")):
            if type(part).__name__ == "File":
                part.file_ = reference
            else:
                part.file = reference
            part.filename = reference
            part.mime_type = mime
        qq = convert(NativeEvent("aiocqhttp", "feiyu-onebot", parts=parts))
        lark = convert(NativeEvent("lark", "office", parts=parts))
        self.assertEqual(qq.media, lark.media)
        self.assertEqual([item.kind for item in qq.media], ["image", "record", "file"])
        self.assertEqual([item.reference for item in qq.media], ["image.png", "voice.ogg", "notes.txt"])
        self.assertEqual(qq.media[2].filename, "notes.txt")
        self.assertEqual(qq.media[1].content_type, "audio/ogg")

    def test_qq_conversion_reads_structured_segments(self):
        msg = convert(NativeEvent("aiocqhttp", "feiyu-onebot", group="17",
                                  parts=[At("900"), Reply("12", "33")],
                                  raw={"message": [{"type": "at", "data": {"qq": 45}}]}))
        self.assertEqual(msg.conversation.provider, QQ)
        self.assertEqual((msg.conversation.peer, msg.sender.subject, msg.message_id), ("17", "32", "42"))
        self.assertEqual(msg.mentions, ("900", "45"))
        self.assertEqual(msg.reply_to, "12")
        self.assertEqual(msg.quoted_sender, "33")
        self.assertEqual(msg.adapter_id, "astrbot")
        self.assertEqual(msg.timestamp, 1771000000)


    async def test_binding_uses_cross_platform_proof_and_cannot_replay(self):
        target = Account(self.lark, "ou_owner")
        invitation = self.ids.issue_platform_link(self.owner)
        with self.assertRaises(PermissionError):
            self.ids.confirm_platform_link(Account(QQ, "same-platform"), invitation)
        proof = NativeEvent(sender="ou_owner", text="/link " + invitation)
        await self.deliver(proof)
        self.assertIn("账号验证已完成", proof.sent[0])
        self.assertEqual(self.ids.resolve(target), (self.ids.principal_id(self.owner), Role.OWNER))
        owner_id = self.ids.principal_id(self.owner)
        self.assertEqual(str(UUID(owner_id)), owner_id)
        self.assertEqual(self.ids.principal_id(target), owner_id)
        event = convert(NativeEvent(sender="ou_owner"))
        self.assertEqual(self.runtime.authorize(event).principal_id, owner_id)
        with self.assertRaises(PermissionError):
            self.ids.confirm_platform_link(target, invitation)
        with self.assertRaises(PermissionError):
            self.ids.provision(Account(self.second, "31"), target, Role.ADMIN)
        self.ids.unlink(self.owner, target)
        await self.deliver(NativeEvent(sender="ou_owner"))
        self.assertEqual(self.ids.resolve(target), (None, Role.VISITOR))
        self.assertIsNone(self.ids.principal_id(target))

    def test_only_one_linked_account_per_platform_across_invitation_paths(self):
        first = Account(self.lark, "ou_first")
        second = Account(ProviderId("lark", "new-instance"), "ou_second")
        third = Account(self.lark, "ou_third")
        first_token = self.ids.invite(self.owner, self.owner, first)
        second_token = self.ids.invite(self.owner, self.owner, second)
        self.ids.confirm(first, first_token)
        principal = self.ids.principal_id(self.owner)
        self.assertEqual(self.ids.platform_accounts(principal, "lark"), (first,))

        with self.assertRaisesRegex(ValueError, "Only one account"):
            self.ids.confirm(second, second_token)
        with self.assertRaisesRegex(ValueError, "Only one account"):
            self.ids.invite(self.owner, self.owner, third)
        previous = self.ids.observe(second)
        with self.assertRaisesRegex(ValueError, "Only one account"):
            self.ids.confirm_platform_link(second, self.ids.issue_platform_link(self.owner))
        self.assertEqual(self.ids.pending_principal_cleanup(), ())
        self.assertEqual(self.ids.principal_id(second), previous)

    async def test_platform_link_cleanup_is_transactional_and_recoverable(self):
        from fat_fish.gateway.platform_gateway import PlatformGateway

        target = Account(self.lark, "ou_retired")
        previous = self.ids.observe(target)
        token = self.ids.issue_platform_link(self.owner)
        with patch.object(self.ids, "_audit", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                self.ids.confirm_platform_link(target, token)
        self.assertEqual(self.ids.principal_id(target), previous)
        self.assertEqual(self.ids.pending_principal_cleanup(), ())
        self.assertEqual(self.ids.confirm_platform_link(target, token), previous)
        self.assertEqual(self.ids.principal_id(target), self.ids.principal_id(self.owner))
        restarted = IdentityDirectory(self.ids.path)
        self.assertEqual(restarted.pending_principal_cleanup(), ((previous, 15),))

        gateway = PlatformGateway(private=self.ids.path.parent)
        gateway.chat_settings.erase_principal = Mock(side_effect=RuntimeError("temporary failure"))
        gateway.memory_bridge.erase_private_principal = AsyncMock(return_value=False)
        await gateway._clean_retired_principal(restarted, previous, 15)
        self.assertEqual(restarted.pending_principal_cleanup(), ((previous, 9),))
        gateway.chat_settings.erase_principal.side_effect = None
        gateway.memory_bridge.erase_private_principal.return_value = True
        await gateway._clean_retired_principal(restarted, previous, 9)
        self.assertEqual(restarted.pending_principal_cleanup(), ())

    async def test_only_one_running_instance_for_builtin_platform(self):
        alternate = ProviderId("lark", "alternate")
        self.runtime.register(VerifiedProvider(alternate))
        self.assertFalse(await self.runtime.enable(alternate))
        self.assertTrue(self.runtime.connections[self.lark].enabled)
        await self.runtime.disable(self.lark)
        self.assertTrue(await self.runtime.enable(alternate))
        self.assertTrue(self.runtime.connections[self.second].enabled)

    async def test_failed_start_keeps_platform_reserved_until_cleanup(self):
        await self.runtime.disable(self.lark)
        failing = self.providers[self.lark]
        failing.fail = True
        cleanup_entered, allow_cleanup = asyncio.Event(), asyncio.Event()

        async def stop():
            cleanup_entered.set()
            await allow_cleanup.wait()

        failing.stop = stop
        alternate = ProviderId("lark", "alternate")
        self.runtime.register(VerifiedProvider(alternate))
        start = asyncio.create_task(self.runtime.enable(self.lark))
        try:
            await asyncio.wait_for(cleanup_entered.wait(), timeout=1)
            self.assertFalse(await self.runtime.enable(alternate))
        finally:
            allow_cleanup.set()
            self.assertFalse(await start)
        self.assertTrue(await self.runtime.enable(alternate))

    def test_unlink_revokes_issuing_account_and_preserves_binding_audit(self):
        alias = Account(self.lark, "ou_alias")
        target = Account(self.second, "target")
        self.ids.confirm(alias, self.ids.invite(self.owner, self.owner, alias))
        invitation = self.ids.invite(alias, alias, target)
        self.ids.unlink(self.owner, alias)
        self.ids.confirm(alias, self.ids.invite(self.owner, self.owner, alias))
        with self.assertRaises(PermissionError):
            self.ids.confirm(target, invitation)
        with self.ids.transaction() as db:
            audit = db.execute("""SELECT verification_method,revoked_by FROM identity_bindings
                WHERE address=? ORDER BY revoked_at IS NULL""", (alias.storage_key,)).fetchall()
        self.assertEqual(audit, [("adapter-invitation", self.owner.storage_key),
                                 ("adapter-invitation", None)])




    async def test_scope_trigger_duplicate_and_id_isolation(self):
        lark_user = Account(self.lark, "32")
        second_user = Account(self.second, "32")
        person = self.provision(lark_user, Role.MEMBER)
        self.assertNotEqual(person, self.provision(second_user, Role.MEMBER))
        group = NativeEvent(group="17", parts=[At("900")])
        self.ids.set_room(self.owner, convert(group).conversation, "mention", (lark_user,))
        unmentioned = NativeEvent(group="17", ident="unmentioned-17")
        unrelated = NativeEvent("synthetic", "other", group="17", parts=[At("900")])
        for event in (unmentioned, unrelated, group):
            await self.deliver(event)
        replay = NativeEvent(group="17", parts=[At("900")])
        await self.deliver(replay)
        self.assertEqual(group.sent, ["业务回复"])
        self.assertTrue(all(event.stopped for event in (unmentioned, unrelated, replay)))
        self.assertNotEqual(convert(group).event_id, convert(unrelated).event_id)

    async def test_web_progress_uses_checked_send_before_final_answer(self):
        from fat_fish.gateway.reply_schedule import WEB_PROGRESS_TYPE
        from fat_fish.integrations import web_chat

        class Chain(SimpleNamespace):
            def message(self, text):
                self.text = text
                return self

        self.provision(Account(self.lark, "32"), Role.MEMBER)
        event = NativeEvent(text="读一下这个网页 https://example.org")
        event.is_stopped = lambda: event.stopped
        event.set_extra("_ffa_ingress_monotonic", asyncio.get_running_loop().time() - 6)

        async def downstream():
            event.set_extra("_ffa_webresearch", lambda: True)
            event.set_extra("_ffa_agent_running", True)
            web_chat.start_web_progress(event)
            await asyncio.wait_for(event.get_extra("_ffa_web_progress_task"), 2)
            self.assertEqual([m.type for m in event.sent], [WEB_PROGRESS_TYPE, WEB_PROGRESS_TYPE])
            self.assertTrue(event.sent[0].text.startswith('【系统】'))
            self.assertFalse(event.sent[1].text.startswith('【系统】'))
            self.assertIsNone(event.get_extra("_ffa_native_reply_complete"))
            web_chat.start_web_progress(event, "重复提示")
            event.set_extra("_ffa_agent_finished", True)
            await event.send("最终回答")

        with patch.dict(sys.modules, {"astrbot.api.event": SimpleNamespace(MessageChain=Chain)}):
            await self.gateway.run(event, downstream)
        self.assertEqual(event.sent[2:], ["最终回答"], (event.sent, event.get_extra("_ffa_daily_natural")))
        self.assertIsNotNone(event.get_extra("_ffa_native_reply_complete"))

    async def test_concurrent_events_and_fault_isolation(self):
        for address in self.providers:
            self.provision(Account(address, "32"), Role.MEMBER)
        first = NativeEvent()
        second = NativeEvent("synthetic", "other")
        entered = set()
        ready = asyncio.Event()

        def handler(event):
            async def downstream():
                entered.add(event.instance)
                if len(entered) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 2)
                if event is first:
                    raise ConnectionError("adapter disconnected")
                await event.send("independent reply")
            return downstream

        await asyncio.gather(*(self.gateway.run(e, handler(e)) for e in (first, second)))
        self.assertTrue(first.stopped)
        self.assertEqual(second.sent, ["independent reply"])
        self.providers[self.lark].fail = True
        self.assertEqual(await self.runtime.health(self.lark), "unhealthy")
        self.assertEqual(await self.runtime.health(self.second), "running")

    async def test_push_permissions_capabilities_and_revoke_before_reply(self):
        person = Account(self.lark, "32")
        self.provision(person, Role.MEMBER)
        event = NativeEvent()
        target = convert(event).conversation
        context_delivery = Mock()
        self.runtime.on_context_delivery = context_delivery
        self.assertTrue(await self.runtime.send(person, target, Outgoing("提醒"), "job", proactive=True))
        self.assertFalse(await self.runtime.send(person, target, Outgoing("提醒"), "job", proactive=True))
        with self.assertRaises(ValueError):
            await self.runtime.send(person, target, Outgoing("引用", reply_to="1"), "quote")
        with self.assertRaises(PermissionError):
            await self.runtime.send(Account(self.second, "32"), target, Outgoing("泄露"), "deny")
        self.assertEqual(len(self.providers[self.lark].deliveries), 1)
        principal = self.runtime.permissions.conversation(person, target).principal_id
        context_delivery.assert_called_once_with(principal, target, Outgoing("提醒"))

        async def downstream():
            self.provision(person, Role.BLOCKED)
            await event.send("must not leak")

        with self.assertRaises(asyncio.CancelledError):
            await self.gateway.run(event, downstream)
        self.assertEqual(event.sent, [])

    async def test_unknown_adapter_and_spoofed_bot_denied(self):
        self.provision(Account(self.lark, "32"), Role.MEMBER)
        wrong_bot = NativeEvent(bot="wrong")
        wrong_instance = NativeEvent(instance="wrong")
        for event in (wrong_bot, wrong_instance):
            await self.deliver(event)
            self.assertTrue(event.stopped)
            self.assertEqual(event.sent, [])

    async def test_disabled_provider_and_durable_identity(self):
        person = Account(self.lark, "32")
        ident = self.provision(person, Role.MEMBER)
        await self.runtime.disable(self.lark)
        blocked = NativeEvent()
        await self.deliver(blocked)
        self.assertTrue(blocked.stopped)
        reloaded = PlatformGateway(private=self.private).communication()
        self.assertEqual(reloaded.identities.resolve(person), (ident, Role.MEMBER))
        self.assertEqual(await self.runtime.health(self.lark), "disabled")

    async def test_declared_native_provider_only_routes_observed_sessions(self):
        await self.runtime.disable(self.lark)
        address = ProviderId("lark", "native-lark")
        alice = Account(address, "ou_alice")
        bob = Account(address, "ou_bob")
        for account in (alice, bob):
            self.provision(account, Role.MEMBER)
        cfg = {"schema": 2, "providers": [
            {"provider": "astrbot", "platform": "lark", "instance": "native-lark", "bot": "900"},
        ]}
        (self.private / "ffa-communication.json").write_text(json.dumps(cfg))
        native = SimpleNamespace(meta=lambda: SimpleNamespace(name="lark"), bot_open_id="")
        self.gateway.context = SimpleNamespace(get_platform_inst=lambda name: native)
        self.addAsyncCleanup(self.gateway.stop_configured)
        await self.gateway.start_configured()
        self.assertEqual(await self.runtime.health(address), "unhealthy")
        native.bot_open_id = "ou_wrong_bot"
        self.assertEqual(await self.runtime.health(address), "unhealthy")
        native.bot_open_id = "900"
        first = NativeEvent(instance=address.instance, sender=alice.subject, thread="pinned-session")
        colliding = NativeEvent(instance=address.instance, sender=bob.subject, thread="pinned-session")
        async def sdk_reply(event, target, result, send):
            await send(result)
            return NativeReplyReceipt("om_fixture", True)

        make_reply = AsyncMock(side_effect=sdk_reply)
        with patch.object(self.runtime.connections[address].provider, "reply_native", make_reply):
            await self.deliver(first)
            await self.deliver(colliding)
        make_reply.assert_awaited_once()
        self.assertEqual(first.sent, ["业务回复"])
        self.assertTrue(colliding.stopped)
        self.assertEqual(colliding.sent, [])
        route = convert(colliding).conversation
        with self.assertRaises(PermissionError):
            await self.runtime.send(bob, route, Outgoing("mismatched native target"), "bad-route")

    def test_native_chat_log_filters_private_payloads_and_keeps_diagnostics(self):
        record = logging.LogRecord("astrbot", logging.INFO, "event_bus.py", 1, "/link synthetic-token", (), None)
        record.category = "user_chat"
        for platform in ("lark", "bilibili", "aiocqhttp", "qq"):
            record.platform_type = platform
            self.assertFalse(filter_native_chat_outline(record))
        record.category = "connection"
        self.assertTrue(filter_native_chat_outline(record))
