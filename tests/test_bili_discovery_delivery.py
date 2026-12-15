import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.gateway.platform_gateway import PlatformGateway


class BiliDiscoveryDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.gateway = PlatformGateway(private=Path(self.folder))
        self.room = SimpleNamespace(provider="qq", kind=ChatKind.PRIVATE, storage_key="room")
        self.sender = SimpleNamespace(storage_key="owner")
        self.message = SimpleNamespace(conversation=self.room, sender=self.sender, reply_to=None, media=(), text="")
        self.recalled = Mock(return_value=False)
        self.runtime = SimpleNamespace(
            connections={"qq": SimpleNamespace(enabled=True, provider=SimpleNamespace(is_recalled=self.recalled))},
            send=AsyncMock(return_value=True),
            outbound_state=Mock(return_value=None), ready_for_push=AsyncMock(return_value=True),
        )
        self.tasks = SimpleNamespace(
            _platform_account=lambda: "bot",
            authorized=Mock(return_value=True),
            status=Mock(side_effect=[
                {"state": "leased", "result": {"reason": "waiting_for_verified_teardown"}},
                {"state": "succeeded", "result": {
                    "status": "related", "anchor": "https://www.bilibili.com/video/BV11TCgz8EFb",
                    "items": [{"title": "测试候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
                }},
            ]),
            scheduler=SimpleNamespace(notify=Mock()),
            store=SimpleNamespace(discovery_reply_origin=Mock(return_value=""), finish_discovery_reply=Mock()),
        )

    async def test_pending_bili_task_waits_once_by_mode_before_separate_final_result(self):
        from fat_fish.commands.usage_mode import set_mode

        self.message.text = "/bili explore"
        for mode in ("daily", "developer"):
            set_mode(self.folder, mode)
            self.runtime.send.reset_mock()
            waiting = {"state": "leased", "purpose": "exploration"}
            finished = {"state": "succeeded", "purpose": "exploration",
                        "result": {"status": "partial", "text": "本次摘要"}}
            self.tasks.status.side_effect = [waiting] * 4 + [finished]
            with (patch("fat_fish.integrations.web_chat.PROGRESS_SECONDS", 0),
                  patch("fat_fish.gateway.platform_gateway.asyncio.sleep", new=AsyncMock())):
                await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
            sent = self.runtime.send.await_args_list
            self.assertEqual(len(sent), 3 if mode == "developer" else 2)
            if mode == "developer":
                self.assertTrue(sent[0].args[2].text.startswith("【系统】"))
            self.assertFalse(sent[-2].args[2].text.startswith("【系统】"))
            self.assertEqual(sent[-1].args[2].text, "【系统】本次摘要")
            self.assertEqual(len(set(call.args[3] for call in sent)), len(sent))

    async def test_bili_wait_rechecks_task_before_each_send(self):
        waiting = {"state": "queued"}
        self.tasks.status.side_effect = [waiting, {"state": "cancelled"}]
        await self.gateway._bili_wait_notice(self.tasks, self.runtime, self.message, "principal", "task",
                                             lambda: True, waiting)
        self.runtime.send.assert_awaited_once()
        self.assertTrue(self.runtime.send.await_args.args[2].text.startswith("【系统】"))

    async def test_manual_exploration_starts_outbox_and_describes_receipts_in_chinese(self):
        from fat_fish.communication.model import ProviderId

        provider = ProviderId("qq", "test")
        self.room.provider = provider
        self.runtime.connections[provider] = self.runtime.connections["qq"]
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        self.tasks.submit_exploration = Mock(return_value="internal-test-task")
        self.tasks.status = Mock(return_value={"purpose": "exploration", "state": "leased", "result": None})
        with patch.object(self.gateway, "_start_external_reads", return_value=self.tasks), patch.object(
            self.gateway, "_notify_bili_discovery", return_value=True,
        ) as notify:
            queued = await self.gateway._bili_command(self.runtime, self.message, admission, ["/bili", "explore"], None)
            status = await self.gateway._bili_command(self.runtime, self.message, admission, ["/bili", "status"], None)
        self.tasks.submit_exploration.assert_called_once_with(self.message, "principal", None, discovery_origin="",
                                                               deliver_on_complete=False)
        notify.assert_called_once_with(self.tasks, self.runtime, self.message, "principal", "internal-test-task", auto=True)
        self.tasks.status.assert_called_once_with(self.message, "principal", None)
        self.assertEqual(queued, "已安排探索，完成后会在这里告诉你。")
        self.assertEqual(status, "探索正在处理。")

    def test_discovery_status_hides_internal_state_and_untrusted_reason(self):
        for state, text in (("queued", "查询正在排队。"), ("leased", "查询正在进行。"),
                            ("expired", "这次查询已过期。")):
            self.assertEqual(self.gateway._format_bili_discovery({"state": state, "result": None}), text)
        result = {"status": "unavailable", "reason": "FFA internal JSON", "error": "unknown"}
        reply = self.gateway._format_bili_discovery({"state": "failed", "result": result})
        self.assertEqual(reply, "暂时没有可展示的 B 站搜索结果。")

    async def test_exploration_terminal_receipt_uses_same_outbox_without_raw_state(self):
        self.tasks.status = Mock(return_value={"purpose": "exploration", "state": "succeeded", "result": {
            "status": "skipped", "reason": "exploration_evidence_unavailable", "internal": "hidden",
        }})
        await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
        self.assertEqual(self.runtime.send.await_args.args[2].text,
                         "【系统】本次探索已跳过。没有取得足够的公开视频资料。")
        self.tasks.store.finish_discovery_reply.assert_called_once_with("task")

    async def test_natural_exploration_does_not_inherit_synthetic_slash_notice(self):
        from fat_fish.communication.model import Account, Conversation, MessageEvent, ProviderId
        from fat_fish.gateway.management_event import _ManagementEvent

        provider = ProviderId("qq", "fixture")
        self.runtime.connections[provider] = self.runtime.connections["qq"]
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "owner")
        original = MessageEvent(room, Account(provider, "owner"), "request", 0, "找个视频推荐给我")
        event = _ManagementEvent(SimpleNamespace(), original)
        self.tasks.submit_exploration = Mock(return_value="task")
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        with patch.object(self.gateway, "_start_external_reads", return_value=self.tasks), patch.object(
            self.gateway, "_notify_bili_discovery", return_value=True,
        ) as notify:
            await self.gateway._bili_command(self.runtime, replace(original, text="/bili explore push"),
                                              admission, ["/bili", "explore", "push"], event)
        self.tasks.submit_exploration.assert_not_called()
        notify.assert_not_called()

    async def test_daily_slash_exploration_preserves_fixed_notices_after_recovery(self):
        from fat_fish.commands.usage_mode import render
        from fat_fish.communication.model import Account, Conversation, MessageEvent, ProviderId
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "fixture")
        self.runtime.connections[provider] = self.runtime.connections["qq"]
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "owner")
        tasks = OwnerReadTasks(Path(self.folder) / "notices.sqlite", lambda: self.runtime, lambda: {})
        tasks.authorized = Mock(return_value=True)
        for index, (text, state, result, expected) in enumerate((
            ("/bili explore push", "failed", {"reason": "read_failed"}, "【系统】探索未完成。暂时没有取得可用资料。"),
            ("/bili explore push", "failed", {"status": "partial"}, "【系统】探索未完成。暂时没有取得可用资料。"),
            ("/bili explore push", "succeeded", {"status": "batch_complete", "recommendation_review": True},
             "【系统】本轮探索结束，没有找到能确认符合你兴趣的候选。"),
            ("/bili explore", "succeeded", {"status": "partial", "text": "只有简介。"}, "【系统】只有简介。"),
            ("帮我探索一下", "failed", {"reason": "read_failed"}, "【系统】探索未完成。暂时没有取得可用资料。"),
            ("帮我探索一下", "succeeded", {"status": "complete", "text": "我发现了新内容。"}, "我发现了新内容。"),
        )):
            with self.subTest(index=index):
                message = MessageEvent(room, Account(provider, "owner"), str(index), 0, text)
                task = tasks._enqueue(message, "principal", None, discovery_origin="", exploration={"bot": "1"})
                lease = tasks.store.claim(60)
                self.assertNotIn(text, str(lease.payload))
                self.assertTrue(tasks.store.finish(lease, state=state, document=result))
                (saved, recovered, principal), = tasks.recoverable_discovery_replies()
                self.assertEqual(saved, task)
                self.assertEqual(recovered.text, "")
                await self.gateway._deliver_bili_discovery(tasks, self.runtime, recovered, principal, task)
                self.runtime.send.assert_awaited_once()
                self.assertEqual(render(self.runtime.send.await_args.args[2].text, "daily"), expected)
                self.runtime.send.reset_mock()

    def test_latest_exploration_status_does_not_select_another_scope_or_scheduled_task(self):
        from fat_fish.tasks.store import TaskStore

        store = TaskStore(Path(self.folder) / "exploration-status.sqlite", clock=lambda: 10)
        first = store.submit("origin", "manual", {"exploration": {"bot": "1"}}, priority=3, expires=100)
        store.submit("origin", "automatic", {"exploration": {"schedule": 1}}, priority=3, expires=100)
        store.submit("other", "manual", {"exploration": {"bot": "1"}}, priority=3, expires=100)
        self.assertEqual(store.status("origin", None), store.status("origin", first))
        self.assertEqual(store.status("origin", None), {"purpose": "exploration", "state": "queued", "result": None})
        self.assertIsNone(store.status("unrelated", None))

    async def test_screenshot_sends_verified_local_jpeg_to_original_private_route(self):
        from io import BytesIO
        from PIL import Image
        from fat_fish.communication.model import Capability

        with BytesIO() as buffer:
            Image.new("RGB", (64, 32), "blue").save(buffer, format="JPEG")
            image = buffer.getvalue()
        self.runtime.connections["qq"].provider.capabilities = {Capability.IMAGE}
        self.tasks.status = Mock(return_value={"state": "succeeded", "result": {"status": "screenshot", "seconds": 8}})
        self.tasks.namespace = Mock(return_value="owner-room")
        self.tasks.store.discovery_screenshot = Mock(return_value=image)
        files = []

        async def send(actor, target, reply, operation, *, recheck):
            self.assertEqual((actor, target), (self.sender, self.room))
            self.assertEqual(operation, "bili-discovery:task")
            self.assertTrue(recheck())
            self.assertIn("8 秒", reply.text)
            media, = reply.media
            self.assertEqual((media.kind, media.content_type), ("image", "image/jpeg"))
            path = Path(media.reference)
            self.assertEqual(path.read_bytes(), image)
            self.assertNotIn(media.reference, reply.text)
            files.append(path)
            return True

        self.runtime.send.side_effect = send
        await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
        self.tasks.store.discovery_screenshot.assert_called_once_with("task", "owner-room")
        self.tasks.store.finish_discovery_reply.assert_called_once_with("task")
        self.runtime.send.assert_awaited_once()
        self.assertFalse(files[0].exists())

    async def test_screenshot_preflight_reports_the_verified_source_limit(self):
        from fat_fish.communication.model import Capability, ProviderId

        provider = ProviderId("qq", "fixture")
        self.room.provider = provider
        self.runtime.connections = {provider: SimpleNamespace(enabled=True, provider=SimpleNamespace(
            capabilities={Capability.IMAGE},
        ))}
        cases = [
            ({"authentication": "anonymous", "metadata": {"parts": [{}], "duration_seconds": 96}}, "96 秒"),
            ({"authentication": "anonymous", "metadata": {"parts": [{}, {}], "duration_seconds": 16}}, "多个分 P"),
            ({"authentication": "bot", "metadata": {}}, "没有核实到此视频的公开播放资料"),
        ]
        for evidence, reason in cases:
            with self.subTest(reason=reason):
                receipt = await self.gateway._enqueue_bili_chat_media(
                    self.runtime, self.message, "principal", evidence, "screenshot", lambda: True, timestamp=8,
                )
                self.assertIn(reason, receipt)

    async def test_bili_read_delivery_requires_original_dm_revision(self):
        from fat_fish.communication.model import Account, Conversation, MessageEvent, ProviderId

        address = ProviderId("bilibili", "direct")
        room = Conversation(address, "123", ChatKind.PRIVATE, "789", "dm")
        message = MessageEvent(room, Account(address, "789"), "101", 0, "")
        admission = SimpleNamespace(principal_id="principal", role=Role.OWNER)
        self.runtime.authorize = Mock(return_value=admission)
        self.runtime.seen = SimpleNamespace(delivery=Mock(side_effect=["completed", None]))
        self.runtime.identities = SimpleNamespace(verified_native_scope=Mock(return_value=nullcontext()))
        self.gateway._bili_read_dm_revision = Mock(return_value=3)
        send = AsyncMock(return_value=True)
        self.gateway._external_dm = SimpleNamespace(task_reply=send)
        document = {"result": {"status": "partial", "summary": {"status": "generated", "text": "一段有出处的摘要。"},
                               "source": {"url": "https://www.bilibili.com/video/BV11TCgz8EFb"}}}
        await self.gateway._deliver_bili_dm_read(self.runtime, message, "principal", "dm:2", document, lambda: True)
        send.assert_not_called()
        await self.gateway._deliver_bili_dm_read(self.runtime, message, "principal", "dm:3", document, lambda: True)
        self.assertEqual(send.await_args.args[1], message)
        self.assertIn("一段有出处的摘要。", send.await_args.args[3])
        self.assertNotIn("只读到部分内容", send.await_args.args[3])
        fence = send.await_args.args[4]
        self.assertTrue(fence())
        self.gateway._bili_read_dm_revision.return_value = 4
        self.assertFalse(fence())
        self.runtime.send.assert_not_called()

    async def test_dm_terminal_reply_waits_for_ingress_and_survives_native_poll_scope(self):
        import hashlib

        from fat_fish.communication.model import Account, NativeReplyReceipt, NotSubmitted, ProviderId
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.external_platform.bili_inbox import BiliInbox
        from fat_fish.external_platform.bili_poller import BiliDmService
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        root = Path(self.folder)
        gateway = self.gateway
        runtime = gateway.communication()
        address = ProviderId("bilibili", "direct")
        owner = Account(ProviderId("qq", "fixture"), "456")
        peer = Account(address, "789")
        directory = runtime.identities
        directory.confirm_owner_challenge(owner, directory.issue_owner_challenge(owner))
        principal = directory.principal_id(owner)
        token = directory.invite(owner, owner, peer, context="fixture")
        directory.confirm_scoped_invitation(peer, hashlib.sha256(token.encode()).hexdigest(),
                                            "fixture", directory.clock(), authorize=lambda: True)
        runtime.register(BiliInboxProvider(address, "123"))
        await runtime.enable(address)
        runtime.seen.open()
        self.addCleanup(runtime.seen.close)
        access = BiliAccessStore(root / "dm-policy.db", "123")
        access.sync_chat_bindings(directory.verified_chat_bindings(address))
        inbox = BiliInbox(root / "dm-inbox.db")
        scope = dict(instance="direct", bot="123", peer="789")
        revision = access.dm_revision(peer.subject)
        self.assertTrue(inbox.bind_grant(**scope, revision=revision))
        rows = [dict(sender=peer.subject, type=1, key=str(ident), ts=ident, text="读取测试")
                for ident in range(1, 5)]
        self.assertTrue(inbox.stage(**scope, expected_cursor=None, next_cursor="seed", rows=rows,
                                    grant_revision=revision))
        messages = inbox.pending(**scope)
        failure, success, withdrawn, rejected = messages
        for message in messages:
            self.assertTrue(runtime.seen.begin_delivery("ingress", message.event_id))
            directory.set_native_access(message.sender, message.conversation, allowed=False)

        output = []

        async def task_reply(runtime, message, admission, body, allowed):
            async def submit(authorize):
                if message == rejected:
                    raise NotSubmitted("fixture preflight")
                self.assertTrue(allowed())
                authorize()
                output.append((message.message_id, body))
                return NativeReplyReceipt("999", message != success)

            return await runtime.reply(message, admission, "bili-read", submit, check_on_submit=True,
                                       commit=allowed, persistent=True)

        gateway._external_dm = BiliDmService(instance="direct", access=access, inbox=inbox,
                                            fetch_page=AsyncMock(), authorize_scope=AsyncMock(return_value=True),
                                            handle=AsyncMock(), task_reply=task_reply)
        tasks = OwnerReadTasks(root / "read.db", lambda: runtime,
                              lambda: {"global_features": {"webresearch": True}},
                              dm_revision=gateway._bili_read_dm_revision)
        target = "https://www.bilibili.com/video/BV11TCgz8EFb"
        failure_id = tasks.submit(failure, principal, target)
        self.assertIsNone(runtime.authorize(failure))
        with patch("fat_fish.integrations.bilibili_read.read_target", AsyncMock(return_value=(
            '{"status":"unavailable","failure_code":"bot_auth","reason":"fixture"}'
        ))):
            await tasks.scheduler.executor.run_once()

        async def finish_ingress(delay):
            self.assertEqual(delay, 1)
            self.assertEqual(output, [])
            self.assertEqual(tasks.store.discovery_reply_origin(failure_id), f"dm:{revision}")
            for message in messages:
                runtime.finish_receive(message, "completed")
                inbox.acknowledge(message)

        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock(side_effect=finish_ingress)):
            await gateway._deliver_bili_discovery(tasks, runtime, failure, principal, failure_id)
        self.assertIn("这次没读到这条内容", output[0][1])
        self.assertIn("DeepSeek Harness", output[0][1])
        self.assertNotIn("fixture", output[0][1])
        self.assertIsNone(tasks.store.discovery_reply_origin(failure_id))

        origin = f"dm:{revision}"
        status = {"result": {"status": "partial", "summary": {"status": "generated", "text": "阅读摘要"},
                             "source": {"url": target}}}
        for _ in range(2):
            self.assertTrue(await gateway._deliver_bili_dm_read(runtime, success, principal, origin,
                                                               status, lambda: True))
        self.assertEqual(len(output), 2)
        self.assertIn("阅读摘要", output[1][1])
        self.assertIsNone(runtime.authorize(success))

        self.assertTrue(inbox.stage(**scope, expected_cursor="seed", next_cursor="next", rows=[],
                                    grant_revision=revision, withdrawn=[withdrawn.message_id]))
        self.assertFalse(tasks.authorized(withdrawn, principal))
        self.assertTrue(await gateway._deliver_bili_dm_read(runtime, withdrawn, principal, origin, status, lambda: True))
        self.assertFalse(await gateway._deliver_bili_dm_read(runtime, rejected, principal, origin, status, lambda: True))
        self.assertEqual(len(output), 2)

    async def test_completes_and_replies_to_original_room_once(self):
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            self.assertTrue(self.gateway._notify_bili_discovery(
                self.tasks, self.runtime, self.message, "principal", "task", auto=True))
            job = self.gateway._discovery_replies["task"]
            self.assertTrue(self.gateway._notify_bili_discovery(
                self.tasks, self.runtime, self.message, "principal", "task", auto=True))
            self.assertIs(self.gateway._discovery_replies["task"], job)
            await job
        self.runtime.send.assert_awaited_once()
        actor, room, text, operation = self.runtime.send.await_args.args
        self.assertEqual((actor, room, operation), (self.sender, self.room, "bili-discovery:task"))
        self.assertIn("相关视频候选", text.text)
        self.assertIn("BV11TCgz8EFb", text.text)
        self.assertNotIn("waiting_for_verified_teardown", text.text)
        allowed = self.runtime.send.await_args.kwargs["recheck"]
        self.assertTrue(allowed())
        self.recalled.return_value = True
        self.assertFalse(allowed())

    async def test_cancelled_query_and_revoked_owner_do_not_send(self):
        self.tasks.status.side_effect = None
        self.tasks.status.return_value = {"state": "cancelled", "result": None}
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
            self.tasks.status.reset_mock()
            self.tasks.authorized.return_value = False
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "task")
        self.tasks.status.assert_not_called()
        self.runtime.send.assert_not_awaited()

    async def test_failed_search_stays_available_for_contextual_retry_when_delivery_is_unknown(self):
        snapshot = {"id": "failed", "state": "failed", "seed": {"search": "公开关键词", "search_page": 2},
                    "result": {"status": "unavailable", "error": "tool_timeout", "reason": "搜索超时"}}
        self.tasks.status = Mock(return_value=snapshot)
        self.tasks.latest_discovery = Mock(return_value=snapshot)
        self.runtime.send.return_value = False
        await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "failed")

        event = SimpleNamespace(unified_msg_origin="qq:private:owner", set_extra=Mock())
        classifier = AsyncMock(return_value=True)
        followup = SimpleNamespace(**(vars(self.message) | {"text": "刚那次再试一下"}))
        with patch("fat_fish.gateway.bili_search_intent.wants_bili_search_retry", classifier):
            target = await self.gateway._natural_bili_page(self.runtime, followup, "principal", event)
            self.assertEqual(target, "failed")
            self.assertEqual(classifier.await_args.kwargs["result"]["搜索请求"], "公开关键词")
            event.set_extra.assert_called_once_with("_ffa_bili_retry_search", True)

            classifier.reset_mock()
            followup.reply_to = "unverified-quote"
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, followup, "principal", event))
            classifier.assert_not_awaited()

    @patch("fat_fish.gateway.bili_search_intent.wants_next_bili_page", new_callable=AsyncMock)
    async def test_natural_next_page_requires_same_owner_chat_and_delivered_search(self, classifier):
        snapshot = {"state": "succeeded", "result": {
            "status": "candidates", "page": 1,
            "items": [{"title": "候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
        }}
        self.tasks.status.side_effect = None
        self.tasks.status.return_value = snapshot
        self.message.text = "下一页"
        event = SimpleNamespace(unified_msg_origin="qq:private:owner")
        classifier.return_value = True

        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", AsyncMock()):
            self.runtime.send.return_value = False
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "first")
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
            classifier.assert_not_awaited()
            self.runtime.send.return_value = True
            await self.gateway._deliver_bili_discovery(self.tasks, self.runtime, self.message, "principal", "first")
        self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event), "first")
        classifier.assert_awaited_once()
        self.assertEqual(self.gateway._recent_commands(("principal", self.room.storage_key)),
                         ["bili search：B 站搜索第 1 页结果已送达（候选，未阅读）。"])
        self.message.text = "查下一页"
        self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event), "first")
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "other-principal", event))
        other_room = SimpleNamespace(provider="qq", kind=ChatKind.PRIVATE, storage_key="other-room")
        other = SimpleNamespace(**(vars(self.message) | {"conversation": other_room}))
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, other, "principal", event))
        classifier.return_value = False
        self.message.text = "下一页"
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
        self.assertEqual(classifier.await_count, 3)
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
        self.assertEqual(classifier.await_count, 4)

        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        self.recalled.return_value = True
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
        self.recalled.return_value = False
        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        scope = self.gateway._bili_page_scope(self.message, "principal")
        self.gateway._bili_page_context[scope] = replace(self.gateway._bili_page_context[scope], expires=0)
        self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
        self.assertEqual(classifier.await_count, 4)

    async def test_contextual_pagination_accepts_embedded_intent_and_verified_native_quotes(self):
        from fat_fish.gateway.quote_context import quote_text_digest

        snapshot = {"state": "succeeded", "result": {
            "status": "candidates", "page": 1,
            "items": [{"title": "绝不发给意图模型的候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}],
        }}
        self.message.text = "/bili search 海豚"
        self.gateway._remember_bili_page(self.message, "principal", "first", snapshot)
        event = SimpleNamespace(unified_msg_origin="qq:private:owner")
        classifier = AsyncMock(return_value=True)
        self.gateway._record_command(("principal", self.room.storage_key), ["/bili", "search"], "搜索结果已送达")
        self.gateway._remember_bili_page(self.message, "principal", "unrelated", {
            "state": "succeeded", "result": {"status": "related"},
        })
        result = {"已送达回执": "【系统】B 站搜索第 1 页，以下是候选。",
                  "搜索请求": "/bili search 海豚", "页码": 1, "候选数量": 1}
        with patch("fat_fish.gateway.bili_search_intent.wants_next_bili_page", classifier):
            self.message.text = "都不是我想要的，还有别的吗"
            self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event),
                             "first")
            classifier.assert_awaited_once_with(self.gateway.context, event.unified_msg_origin,
                                                self.message.text, result=result, chat=(), receipts=(), quoted=False)
            classifier.return_value = False
            unrelated = SimpleNamespace(**(vars(self.message) | {"text": "给我看看漫画第二册"}))
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, unrelated, "principal", event))
            self.message.text = "翻到下一页"
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event))
            self.assertEqual(classifier.await_args.kwargs["chat"], ("给我看看漫画第二册",))
            self.gateway._remember_bili_page(
                SimpleNamespace(**(vars(self.message) | {"text": "/bili search 海豚"})),
                "principal", "first", snapshot,
            )
            classifier.reset_mock()

            verify = AsyncMock(return_value=("-44", quote_text_digest("其他机器人回复")))
            self.runtime.connections["qq"].provider.verify_private_bot_quote = verify
            unverified = SimpleNamespace(**(vars(self.message) | {"text": "下一页", "reply_to": "-44"}))
            self.assertIsNone(await self.gateway._natural_bili_page(self.runtime, unverified, "principal", event))
            classifier.assert_not_awaited()
            verify.return_value = ("-44", quote_text_digest("【系统】" + self.gateway._format_bili_discovery(snapshot)))
            self.message.reply_to = "-44"
            self.message.text = "这一批没有合适的，换下一批看看"
            classifier.return_value = True
            self.assertEqual(await self.gateway._natural_bili_page(self.runtime, self.message, "principal", event),
                             "first")
            classifier.assert_awaited_once_with(self.gateway.context, event.unified_msg_origin,
                                                self.message.text, result=result, chat=("下一页",),
                                                receipts=(), quoted=True)

    async def test_pending_discovery_reopens_after_restart_but_never_replays_transport_claim(self):
        from fat_fish.communication.model import Account, Conversation, MessageEvent, ProviderId
        from fat_fish.gateway.dedup import SeenMessages
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        root = Path(self.folder)
        address = ProviderId("qq", "fixture")
        room = Conversation(address, "99", ChatKind.PRIVATE, "42", "42")
        actor = Account(address, "42")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        origin = "fixture:FriendMessage:42"
        routes = {}
        provider = SimpleNamespace(outbound_origin=routes.get, observe=Mock(side_effect=routes.__setitem__),
                                   is_recalled=Mock(side_effect=lambda message: message.message_id == "4"))
        seen = SeenMessages(root / "sent.sqlite3")
        self.addCleanup(seen.close)
        runtime = SimpleNamespace(connections={address: SimpleNamespace(enabled=True, provider=provider)},
                                  authorize=lambda _: owner, ready_for_push=AsyncMock(return_value=False),
                                  outbound_state=lambda target, op: seen.delivery("outbound:" + target.storage_key, op))
        delivered = []

        async def send(sender, target, outgoing, operation, *, recheck):
            self.assertEqual((sender, target), (actor, room))
            self.assertTrue(recheck())
            if not seen.begin_delivery("outbound:" + target.storage_key, operation):
                return False
            delivered.append((operation, outgoing.text))
            seen.finish_delivery("outbound:" + target.storage_key, operation, "submitted")
            return True

        runtime.send = AsyncMock(side_effect=send)

        def tasks():
            return OwnerReadTasks(root / "queue.sqlite3", lambda: runtime,
                                  lambda: {"global_features": {"webresearch": True}})

        first = tasks()
        events = [MessageEvent(room, actor, str(index), 0, "") for index in (1, 2, 3, 4)]
        old, new, unknown, _ = [first.submit_search(message, "owner", "测试候选", discovery_origin=route)
                                for message, route in zip(events, (None, origin, origin, origin))]
        self.assertEqual(first.submit_search(events[0], "owner", "测试候选", discovery_origin=origin), old)
        result = {"status": "candidates", "page": 1,
                  "items": [{"title": "候选", "url": "https://www.bilibili.com/video/BV1i24P6rEmt"}]}
        for _ in events:
            lease = first.store.claim(10)
            self.assertTrue(first.store.finish(lease, state="succeeded", document=result))
        self.assertTrue(seen.begin_delivery("outbound:" + room.storage_key, "bili-discovery:" + unknown))
        self.assertTrue(seen.finish_delivery("outbound:" + room.storage_key, "bili-discovery:" + unknown, "unknown"))

        reopened = tasks()
        self.gateway.runtime = runtime
        self.gateway._external_reads = reopened
        with patch.object(self.gateway, "communication", return_value=runtime):
            await self.gateway._recover_bili_discovery()
            await asyncio.gather(*self.gateway._discovery_replies.values())
            runtime.send.assert_not_awaited()
            self.assertEqual([task for task, _, _ in reopened.store.pending_discovery_replies()], [new])
            runtime.ready_for_push.return_value = True
            await self.gateway._recover_bili_discovery()
            await asyncio.gather(*self.gateway._discovery_replies.values())
        self.assertEqual([op for op, _ in delivered], ["bili-discovery:" + new])
        self.assertEqual(reopened.store.pending_discovery_replies(), [])
        runtime.send.assert_awaited_once()
        provider.observe.assert_called_once_with(room, origin)
        self.assertEqual({call.args[0].message_id for call in provider.is_recalled.call_args_list}, {"2", "3", "4"})

    async def test_discovery_outbox_is_suppressed_on_cancel_expiry_and_snapshot_restore(self):
        from fat_fish.tasks.store import TaskStore
        from fat_fish_management.external_restore import suspend_external_authority

        root = Path(self.folder)
        clock = [100.0]
        store = TaskStore(root / "ffa-external-reads.db", clock=lambda: clock[0])
        tasks = [store.submit("owner", name, {"search": name}, priority=2, expires=expires, discovery_origin="")
                 for name, expires in (("cancel", 400), ("expire", 120), ("restore", 400))]
        for _ in tasks:
            lease = store.claim(10)
            self.assertTrue(store.finish(lease, state="succeeded", document={"status": "candidates"}))
        self.assertFalse(store.cancel("unrelated", tasks[0]))
        self.assertTrue(store.cancel("owner", tasks[0]))
        self.assertEqual(store.status("owner", tasks[0])["state"], "succeeded")
        clock[0] = 130
        self.assertEqual([task for task, _, _ in store.pending_discovery_replies()], [tasks[2]])
        suspend_external_authority(root)
        self.assertEqual(store.pending_discovery_replies(), [])
        self.assertEqual(store.status("owner", tasks[2])["state"], "succeeded")

    async def test_search_and_next_page_attach_auto_delivery(self):
        self.tasks.submit_search = Mock(return_value="first")
        self.tasks.submit_next_search = Mock(return_value="second")
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        with patch.object(self.gateway, "_start_external_reads", return_value=self.tasks), patch.object(
            self.gateway, "_notify_bili_discovery", return_value=True
        ) as schedule:
            first = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "search", "query"), object())
            next_event = SimpleNamespace(get_extra=lambda key: {"_ffa_bili_expected_page": "first"}.get(key))
            second = await self.gateway._bili_command(
                self.runtime, self.message, admission, ("/bili", "results", "next"), next_event)
        self.tasks.submit_search.assert_called_once_with(self.message, "principal", "query", discovery_origin="")
        self.tasks.submit_next_search.assert_called_once_with(self.message, "principal", expected_task="first",
                                                            discovery_origin="")
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual([call.args[-1] for call in schedule.call_args_list], ["first", "second"])
