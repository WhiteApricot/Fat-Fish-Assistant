"""Exercise the pinned Lark adapter without a live Feishu connection."""
import asyncio
from contextlib import closing
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

from fat_fish.adapters.astrbot_communication import create_provider, convert
from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, DeliveryRejected, Media, NotSubmitted, Outgoing, ProviderId
from fat_fish.communication.registry import ProviderContext

try:
    from astrbot.core.platform.sources.lark.lark_adapter import LarkPlatformAdapter, lark
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import Reply
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    LarkPlatformAdapter = None


@unittest.skipUnless(find_spec("lark_oapi"), "Requires pinned Lark SDK")
class WorkLarkDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_reply_uses_original_private_chat_and_falls_back_when_parent_mismatches(self):
        from fat_fish.work.approvals import ApprovalPreview
        from fat_fish.work.context import task_reply
        from fat_fish.work.service import Origin
        from test_communication import NativeEvent

        api = SimpleNamespace(aget=AsyncMock(), areply=AsyncMock(), acreate=AsyncMock())
        adapter = SimpleNamespace(lark_api=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=api))))
        address = ProviderId("lark", "lark-a")
        provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, AsyncMock()), {})
        raw = SimpleNamespace(chat_type="p2p", chat_id="oc_work", message_id="om_original")
        origin_event = convert(NativeEvent(instance=address.instance, sender="ou_alice", bot="ou_bot",
                                           ident="om_original", raw=raw))
        row = {"origin": json.dumps(vars(Origin.from_message(origin_event, native_quote=True)))}
        reply = task_reply(row, origin_event.sender, origin_event.conversation, "【系统】请确认操作。", kind=ApprovalPreview)
        self.assertEqual(("om_original", "oc_work"), (reply.reply_to, reply.native_chat_id))
        returned = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_receipt"))
        parent = SimpleNamespace(message_id="om_original", chat_id="oc_work", deleted=False,
                                 sender=SimpleNamespace(sender_type="user", id="ou_alice"))
        found = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[parent]))
        with patch.object(provider, "healthy", new=AsyncMock(return_value=True)), \
             patch.object(api, "aget", new=AsyncMock(return_value=found)), \
             patch.object(api, "acreate", new=AsyncMock(return_value=returned)) as send, \
             patch.object(api, "areply", new=AsyncMock(return_value=returned)) as quote:
            receipt = await provider.send_checked(origin_event.conversation, reply, lambda: True)
            self.assertEqual("om_receipt", receipt.message_id)
            self.assertTrue(receipt.verified)
            request = quote.await_args.args[0]
            self.assertEqual("om_original", request.message_id)
            self.assertEqual({"text": reply.text}, json.loads(request.request_body.content))
            send.assert_not_awaited()

            parent.chat_id = "oc_other"
            await provider.send_checked(origin_event.conversation, reply, lambda: True)
            quote.assert_awaited_once()
            self.assertEqual("ou_alice", send.await_args.args[0].request_body.receive_id)
            with self.assertRaises(NotSubmitted):
                await provider.send_checked(origin_event.conversation, reply, lambda: False)
            send.assert_awaited_once()

            report = task_reply({"origin": "{}"}, origin_event.sender, origin_event.conversation, "Agent回复：青松")
            receipt = await provider.send_checked(origin_event.conversation, report, lambda: True)
            self.assertTrue(receipt.verified)
            self.assertEqual(receipt.message_id, "om_receipt")
            self.assertEqual({"text": report.text}, json.loads(send.await_args.args[0].request_body.content))
            quote.assert_awaited_once()


@unittest.skipIf(LarkPlatformAdapter is None, "Requires pinned AstrBot test runtime")
class NativeLarkTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_fast_lark_reply_separates_rejection_unknown_and_partial_chain(self):
        from astrbot.api.message_components import File
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, AsyncMock()), {})
        event = NativeEvent(instance="lark-a", sender="ou_alice", bot="ou_bot", ident="om_in")
        event.bot = adapter.lark_api
        target = convert(event).conversation
        api = adapter.lark_api.im.v1.message
        refused = SimpleNamespace(success=lambda: False, code=230002)
        accepted = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_out"))
        unclear = SimpleNamespace(success=lambda: False, code=230002, raw=SimpleNamespace(status_code=503))

        async def send_part(_, client, **route):
            await client.im.v1.message.areply(route["reply_message_id"])

        with patch.object(LarkMessageEvent, "send_message_chain", side_effect=send_part), \
             patch.object(AstrMessageEvent, "send", new=AsyncMock()) as acknowledged:
            for outcome, error in ((refused, DeliveryRejected), (unclear, ConnectionError),
                                   (TimeoutError(), TimeoutError)):
                with patch.object(api, "areply", side_effect=[outcome]):
                    with self.assertRaises(error):
                        await provider.reply_native(event, target, MessageChain().message("reply"), AsyncMock())
            chain = MessageChain().message("reply")
            chain.chain.append(File(name="file", file="fixture"))
            with patch.object(api, "areply", side_effect=[accepted, refused]):
                with self.assertRaisesRegex(ConnectionError, "partial submission"):
                    await provider.reply_native(event, target, chain, AsyncMock())
            acknowledged.assert_not_awaited()

    async def test_verified_private_reply_uses_chat_id_and_reuses_uuid_on_rejection(self):
        from astrbot.api.event import MessageChain
        from fat_fish.adapters.lark_latency import LarkLatency, attach_send_api
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, AsyncMock()), {})
        raw = SimpleNamespace(chat_type="p2p", chat_id="oc_fixture", message_id="om_in")
        event = NativeEvent(instance="lark-a", sender="ou_alice", bot="ou_bot", ident="om_in", raw=raw)
        event.bot = adapter.lark_api
        event.set_extra("_ffa_platform_authorize", lambda: True)
        timeline = LarkLatency(raw, (time.time(), time.monotonic()))
        event.set_extra("_ffa_lark_latency", timeline)
        result = MessageChain().message("回复")
        target = convert(event).conversation
        api = adapter.lark_api.im.v1.message
        rejected = SimpleNamespace(success=lambda: False, code=230002)
        acknowledged = SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id="om_out"))
        with patch.object(api, "acreate", side_effect=(rejected, acknowledged)) as create, \
             patch.object(AstrMessageEvent, "send", new=AsyncMock()):
            await provider.start()
            detach_send = attach_send_api(adapter)
            try:
                receipt = await provider.reply_native(event, target, result, AsyncMock())
                self.assertEqual(receipt.message_id, "om_out")
                first, retry = [call.args[0] for call in create.await_args_list]
                self.assertEqual((first.receive_id_type, first.request_body.receive_id), ("chat_id", "oc_fixture"))
                self.assertEqual((retry.receive_id_type, retry.request_body.receive_id), ("open_id", "ou_alice"))
                self.assertEqual(first.request_body.uuid, retry.request_body.uuid)
                self.assertEqual([attempt["status"] for attempt in timeline.attempts], [230002, "ok"])
                create.reset_mock(side_effect=True)
                create.side_effect = TimeoutError("ambiguous")
                with self.assertRaises(TimeoutError):
                    await provider.reply_native(event, target, result, AsyncMock())
                create.assert_awaited_once()
            finally:
                detach_send()
                await provider.stop()

    async def test_recall_history_is_single_flight_and_survives_waiter_cancellation(self):
        from fat_fish.adapters.lark_retraction import LarkRetractions
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        event = NativeEvent(instance="lark-a", sender="ou_alice", bot="ou_bot", ident="om_in",
                            raw=SimpleNamespace(chat_id="oc_fixture"))
        event.bot = adapter.lark_api
        started, released = asyncio.Event(), asyncio.Event()

        async def history(_):
            started.set()
            await released.wait()
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[], has_more=False))

        with tempfile.TemporaryDirectory() as directory:
            recalls = LarkRetractions(address, "ou_bot", Path(directory) / "recall.db", AsyncMock())
            recalls.attach(adapter)
            with patch.object(event.bot.im.v1.message, "alist", side_effect=history) as lookup:
                one = asyncio.create_task(recalls.reconcile(event, convert(event), force=True))
                await started.wait()
                two = asyncio.create_task(recalls.reconcile(event, convert(event), force=True))
                await asyncio.sleep(0)
                one.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await one
                self.assertFalse(two.done())
                released.set()
                await two
                lookup.assert_awaited_once()
            recalls.detach()

    async def test_native_ingress_does_not_wait_for_optional_display_profile(self):
        from fat_fish.adapters.lark_latency import attach_native_ingress

        adapter = self.adapter()
        signal = asyncio.Event()
        finished = asyncio.Event()
        raw = lark.im.v1.P2ImMessageReceiveV1({"event": {
            "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
            "message": {"message_id": "om_cold", "chat_id": "oc_test", "chat_type": "p2p",
                        "create_time": "1771000000000", "message_type": "text",
                        "content": json.dumps({"text": "/help"})},
        }})

        async def full_profile(_request):
            await signal.wait()
            finished.set()
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(user=SimpleNamespace(name="Fixture")))

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(adapter.lark_api.contact.v3.user, "aget", side_effect=full_profile), \
             patch("astrbot.core.platform.sources.lark.lark_adapter.sp.put_async", new=AsyncMock()):
            private = Path(directory)
            (private / "ffa-lark-latency").touch()
            restore = attach_native_ingress(adapter, private)
            try:
                await asyncio.wait_for(adapter.convert_msg(raw), 2)
                self.assertIsNone(adapter._event_queue.get_nowait().get_extra("_ffa_lark_latency"))
                raw.event.message.message_id = "om_cold_probe"
                with patch("fat_fish.adapters.lark_latency._probe_active", True):
                    await asyncio.wait_for(adapter.convert_msg(raw), 2)
                event = adapter._event_queue.get_nowait()
                timeline = event.get_extra("_ffa_lark_latency")
                self.assertTrue(timeline.native_observed)
                self.assertEqual(timeline.times["T1"], event.get_extra("_ffa_ingress_monotonic"))
                self.assertGreaterEqual(timeline.times["native_queued"], timeline.times["T1"])
                self.assertEqual(adapter._user_name_cache["ou_alice"][0], "ou_alice")
                self.assertFalse(finished.is_set())
                signal.set()
                await asyncio.wait_for(finished.wait(), 2)
                self.assertEqual(adapter._user_name_cache["ou_alice"][0], "Fixture")
            finally:
                restore()

    async def test_native_post_keeps_text_and_materializes_top_level_files(self):
        from fat_fish.adapters.lark_latency import attach_native_ingress

        adapter = self.adapter()
        content = {"title": "", "content": [[{"tag": "text", "text": "请读取文件中的编号"}]],
                   "files": [{"file_key": "file_v2_fixture", "file_name": "report.docx", "is_folder": False}]}
        raw = lark.im.v1.P2ImMessageReceiveV1({"event": {
            "sender": {"sender_id": {"open_id": "ou_alice"}, "sender_type": "user"},
            "message": {"message_id": "om_fixture", "chat_id": "oc_test", "chat_type": "p2p",
                        "create_time": "1771000000000", "message_type": "post", "content": json.dumps(content)},
        }})
        restore = attach_native_ingress(adapter, None)
        self.addCleanup(restore)
        with patch.object(adapter, "_download_file_resource_to_temp", new=AsyncMock(return_value="fixture.docx")) as download, \
             patch.object(adapter.lark_api.contact.v3.user, "aget",
                          new=AsyncMock(return_value=SimpleNamespace(success=lambda: False))), \
             patch("astrbot.core.platform.sources.lark.lark_adapter.sp.put_async", new=AsyncMock()):
            await adapter.convert_msg(raw)
        event = adapter._event_queue.get_nowait()
        self.assertEqual(convert(event).text, "请读取文件中的编号")
        self.assertEqual([(m.kind, m.filename) for m in convert(event).media], [("file", "report.docx")])
        download.assert_awaited_once_with(message_id="om_fixture", file_key="file_v2_fixture",
                                          message_type="file", file_name="report.docx")
        with patch.object(adapter, "_download_file_resource_to_temp", new=AsyncMock(return_value=None)):
            failed = await adapter._parse_message_components(message_id="om_fixture", message_type="post",
                                                             content=content, at_map={})
        self.assertEqual([type(p).__name__ for p in failed], ["Plain", "File"])
        self.assertFalse(failed[-1].file_)

    def test_history_omits_empty_tool_lists_and_preserves_tool_pairs(self):
        from astrbot.core.agent.message import Message
        from fat_fish.integrations.deepseek_tool_output import clean_assistant_history

        history = [
            Message.model_validate({"role": "assistant", "tool_calls": [
                {"id": "current", "type": "function", "function": {"name": "ffa_manage", "arguments": "{}"}},
            ]}),
            Message(role="tool", content="management result", tool_call_id="current"),
            Message(role="assistant", content="已存的普通答复", tool_calls=[]),
            Message(role="assistant", content="答复保留"),
        ]
        cleaned = clean_assistant_history(history)
        self.assertEqual([x.id for x in cleaned[0].tool_calls], ["current"])
        self.assertEqual(cleaned[1], history[1])
        self.assertEqual(cleaned[2].model_dump(), {"role": "assistant", "content": "已存的普通答复"})
        self.assertEqual(cleaned[3], history[-1])

    def test_history_marks_capability_refusals_as_past_only(self):
        from astrbot.core.agent.message import Message, TextPart
        from fat_fish.integrations.deepseek_tool_output import clean_assistant_history

        text = "本轮无法使用该工具，请求未执行。"
        user = Message(role="user", content=text)
        history = [user, Message(role="assistant", content=text),
                   Message(role="assistant", content=[TextPart(text=text)])]
        cleaned = clean_assistant_history(history)
        self.assertIs(cleaned[0], user)
        self.assertIn("上次请求未执行", cleaned[1].content)
        self.assertEqual(cleaned[1].content, cleaned[2].content[0].text)
        self.assertEqual(history[1].content, text)

    async def test_agent_capabilities_are_independent_at_native_tool_boundary(self):
        from astrbot.core import astr_main_agent
        from fat_fish.commands.agent_tool import ManagementTurn, install_native_tool_boundary, offer_management
        from fat_fish.commands.registry import CommandRegistry
        from fat_fish.integrations.web_search import offer_search
        from test_communication import NativeEvent

        for management, search in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(management=management, search=search):
                event = NativeEvent(text="运行测试命令")
                event.set_extra("_ffa_platform_admission", True)
                event.set_extra("_ffa_platform_authorize", lambda: True)
                registry = CommandRegistry()
                registry.register("sample", routes={"show": {1}}, help="/sample show",
                                  authorize=lambda _: True, handle=AsyncMock())
                execute = AsyncMock(return_value="程序回执")
                turn = ManagementTurn(event, registry, convert(event), lambda: True, lambda: management, execute)
                event.set_extra("_ffa_management_turn", turn)
                request = SimpleNamespace(func_tool=None, system_prompt="")
                await offer_management(event, request)
                offer_search(event, request, {}, enabled=search, may_search=lambda: search, resolved_key="fixture")
                names = {tool.name for tool in request.func_tool.tools} if request.func_tool else set()
                self.assertEqual(names, ({"ffa_manage"} if management else set()) |
                                 ({"ffa_web_search", "ffa_read_url"} if search else set()))
                if not management:
                    continue
                native = request.func_tool.get_tool("ffa_manage")
                run = SimpleNamespace(context=SimpleNamespace(event=event))
                original = astr_main_agent.MAIN_AGENT_HOOKS
                with patch("astrbot.core.pipeline.context_utils.call_event_hook", new=AsyncMock()):
                    restore = install_native_tool_boundary()
                    try:
                        await astr_main_agent.MAIN_AGENT_HOOKS.on_tool_start(run, native, {})
                        with self.assertRaises(PermissionError):
                            await astr_main_agent.MAIN_AGENT_HOOKS.on_tool_start(run, SimpleNamespace(name="ffa_manage"), {})
                        bad = await native.call(run, command="sample", args={"show": True})
                        self.assertEqual(json.loads(bad)["status"], "clarify")
                        results = await asyncio.gather(*(native.call(run, command="sample", args=["show"])
                                                         for _ in range(2)))
                        self.assertEqual(results[0], results[1])
                        execute.assert_awaited_once()
                        event.set_extra("_ffa_search_result_seen", True)
                        self.assertEqual(json.loads(await native.call(run, command="sample", args=["show"]))["status"],
                                         "denied")
                    finally:
                        restore()
                self.assertIs(astr_main_agent.MAIN_AGENT_HOOKS, original)

    async def test_pinned_executor_requires_registered_hook_and_current_authority(self):
        from astrbot.core import astr_main_agent, astr_agent_hooks
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
        from astrbot.core.pipeline import context_utils
        from astrbot.core.provider.entities import LLMResponse, ProviderRequest
        from astrbot.core.star.star_handler import EventType
        from fat_fish.commands.agent_tool import install_native_tool_boundary
        from fat_fish.integrations.web_search import offer_search
        from mcp.types import CallToolResult, TextContent
        from test_communication import NativeEvent

        event = NativeEvent()
        event.plugins_name = None
        event.trace = SimpleNamespace(record=Mock())
        event.clear_result = Mock()
        event.is_stopped = lambda: event.stopped
        event.set_extra("_ffa_platform_admission", True)
        state = {"platform": True, "web": True}
        event.set_extra("_ffa_platform_authorize", lambda: state["platform"])
        request = ProviderRequest(prompt=None)
        offer_search(event, request, {}, enabled=True, may_search=lambda: state["web"], resolved_key="fixture")
        tool = request.func_tool.get_tool("ffa_web_search")
        run = SimpleNamespace(context=SimpleNamespace(event=event), tool_call_timeout=3)
        args = {"query": "公开资料"}
        calls = []
        fail_handler = False

        async def on_using(native_event, selected, arguments):
            calls.append(EventType.OnUsingLLMToolEvent)
            self.assertIs(native_event, event)
            self.assertIs(selected, tool)
            self.assertEqual(arguments, args)
            if fail_handler:
                raise RuntimeError("test hook failure")

        async def on_result(native_event, selected, arguments, result):
            calls.append(EventType.OnLLMToolRespondEvent)
            self.assertIs(selected, tool)
            self.assertIsNotNone(result)

        def subscriptions(kind, **_kwargs):
            method = on_using if kind is EventType.OnUsingLLMToolEvent else on_result
            return [SimpleNamespace(handler_module_path="fixture", handler_name=method.__name__,
                                    handler_full_name=f"fixture.{method.__name__}", event_type=kind, handler=method)]

        async def tool_handler(*_args, **_kwargs):
            calls.append("execute")
            return CallToolResult(content=[TextContent(type="text", text="result")])

        async def execute(selected):
            return [result async for result in FunctionToolExecutor.execute(selected, run, **args)][0]

        wrapped = AsyncMock(wraps=context_utils.call_event_hook)
        with patch.object(context_utils, "call_event_hook", wrapped), \
             patch.object(astr_agent_hooks, "call_event_hook", wrapped), \
             patch.object(context_utils.star_handlers_registry, "get_handlers_by_event_type", side_effect=subscriptions), \
             patch.object(type(tool), "call", new=tool_handler):
            restore = install_native_tool_boundary()
            try:
                hooks = astr_main_agent.MAIN_AGENT_HOOKS
                runner = ToolLoopAgentRunner()
                await runner.reset(SimpleNamespace(provider_config={}), request, run, FunctionToolExecutor, hooks)
                response = LLMResponse(role="tool", tools_call_name=[tool.name],
                                       tools_call_args=[args], tools_call_ids=["fixture"])
                results = [row async for row in runner._handle_function_tools(request, response)]
                self.assertEqual(results[-1].tool_call_result_blocks[0].content, "result")
                self.assertEqual(calls, [EventType.OnUsingLLMToolEvent, "execute", EventType.OnLLMToolRespondEvent])
                self.assertTrue((await execute(tool)).isError)
                await hooks.on_tool_start(run, tool, args)
                state["web"] = False
                self.assertTrue((await execute(tool)).isError)
                with self.assertRaises(PermissionError):
                    await hooks.on_tool_start(run, tool, args)
                self.assertTrue((await execute(tool)).isError)
                state["web"] = True
                await hooks.on_tool_start(run, tool, args)
                state["platform"] = False
                self.assertTrue((await execute(tool)).isError)
                state["platform"] = True
                unknown = SimpleNamespace(name="unknown_tool")
                with self.assertRaises(PermissionError):
                    await hooks.on_tool_start(run, unknown, args)
                self.assertTrue((await execute(unknown)).isError)
                fail_handler = True
                await hooks.on_tool_start(run, tool, args)
                self.assertTrue((await execute(tool)).isError)
                wrapped.side_effect = RuntimeError("dispatcher failed")
                with self.assertRaises(RuntimeError):
                    await hooks.on_tool_start(run, tool, args)
                self.assertTrue((await execute(tool)).isError)
                wrapped.side_effect = None
                wrapped.return_value = True
                await hooks.on_tool_start(run, tool, args)
                self.assertTrue((await execute(tool)).isError)
                self.assertEqual(calls.count("execute"), 1)
            finally:
                restore()

    async def test_deepseek_text_tool_protocol_is_retried_as_a_native_call(self):
        from astrbot.core.agent.message import Message, TextPart
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.provider.entities import LLMResponse
        from fat_fish.integrations.deepseek_tool_output import (
            ToolText, clean_assistant_history, install_deepseek_tool_output,
        )
        from fat_fish.integrations.deepseek_tool_output import clean_reply
        from test_communication import NativeEvent

        fragment = '<｜｜DSML｜｜ parameter name="query" string="true">internal</｜｜DSML｜｜ parameter>'
        self.assertEqual(clean_reply("答复\n" + fragment), "答复")
        stream = ToolText()
        self.assertEqual(stream.consume("答复<｜｜DS"), "答复")
        self.assertEqual(stream.consume("ML｜｜ parameter>internal"), "")
        self.assertEqual(stream.consume("tail"), "")
        user = Message(role="user", content=fragment)
        assistant = Message(role="assistant", content=[TextPart(text=fragment)])
        self.assertEqual(clean_assistant_history([assistant, user]), [user])

        async def fake_responses(runner, *, include_model):
            runner.calls += 1
            if runner.calls == 1 or not runner.recover:
                yield LLMResponse(role="assistant", completion_text=fragment)
            else:
                self.assertIn("API", runner.run_context.messages[0].content)
                yield LLMResponse(role="tool", tools_call_name=[runner.name],
                                  tools_call_args=[{"arg": "example"}], tools_call_ids=["call_test"])

        cases = (("ffa_manage", True, True), ("ffa_web_search", True, True),
                 ("ffa_web_search", True, False), ("ffa_manage", False, False))
        for name, enabled, recover in cases:
            with self.subTest(name=name, enabled=enabled, recover=recover):
                event = NativeEvent()
                event.set_extra("_ffa_platform_admission", True)
                if enabled:
                    event.set_extra("_ffa_native_tools", {name: (None, None)})
                context = SimpleNamespace(context=SimpleNamespace(event=event), messages=[user])
                runner = SimpleNamespace(run_context=context, name=name, recover=recover, calls=0,
                                         provider=SimpleNamespace(provider_config={"api_base": "https://proxy.example/v1"}),
                                         _func_tool_for_provider=lambda: SimpleNamespace(names=lambda: [name]) if enabled else None)
                with patch.object(ToolLoopAgentRunner, "_iter_llm_responses", fake_responses):
                    restore = install_deepseek_tool_output()
                    try:
                        responses = [response async for response in ToolLoopAgentRunner._iter_llm_responses(runner)]
                    finally:
                        restore()
                self.assertEqual(runner.calls, 2 if enabled else 1)
                self.assertEqual(context.messages, [user])
                self.assertEqual(len(responses), 1)
                self.assertEqual(responses[0].tools_call_name, [name] if recover else [])
                self.assertNotIn("internal", responses[0].completion_text or "")
                if not recover:
                    self.assertIn("没能完成", responses[0].completion_text)

    def test_stale_native_tools_are_blocked_independently(self):
        from astrbot.core.provider.entities import LLMResponse
        from fat_fish.integrations.deepseek_tool_output import enforce_offered_tools
        from test_communication import NativeEvent

        event = NativeEvent()
        event.set_extra("_ffa_platform_admission", True)
        for name, other in (("ffa_manage", "ffa_web_search"), ("ffa_web_search", "ffa_manage")):
            with self.subTest(name=name):
                response = LLMResponse(role="tool", completion_text="不可信的成功声明",
                                       tools_call_name=[name], tools_call_args=[{"internal": "value"}],
                                       tools_call_ids=["call_test"])
                enforce_offered_tools(response, {other}, event)
                self.assertEqual(response.role, "assistant")
                self.assertEqual(response.tools_call_name, [])
                self.assertIn("请求未执行", response.completion_text)
                self.assertNotIn("不可信", response.completion_text)

    def test_blocked_repeat_read_preserves_current_bilibili_failure_feedback(self):
        from astrbot.core.provider.entities import LLMResponse
        from fat_fish.integrations.deepseek_tool_output import enforce_offered_tools
        from test_communication import NativeEvent

        event = NativeEvent()
        feedback = "B 站 Bot 登录已失效。请在 DeepSeek Harness 的 Bilibili 设置中重新登录。"
        event.set_extra("_ffa_bili_read_feedback", feedback)
        response = LLMResponse(role="tool", completion_text="",
                               tools_call_name=["ffa_read_url"], tools_call_args=[{}], tools_call_ids=["call_test"])
        enforce_offered_tools(response, set(), event)
        self.assertEqual(response.tools_call_name, [])
        self.assertEqual(response.completion_text, feedback)

    async def test_native_link_replays_signed_state_only_in_same_conversation(self):
        from fat_fish.integrations.web_search import forget_web_history, offer_search
        from test_communication import NativeEvent

        url = "https://example.org/"
        first = {"role": "assistant", "content": "example documentation",
                 "server_tool_calls": [{"calls": [{"status": "completed", "kind": "read_link",
                                                  "page": {"url": url}, "signature": "fixture"}]}]}
        followup = {"role": "assistant", "content": "followup from source"}

        async def read(text, actor="fixture", query="summarize the page"):
            event = NativeEvent(text=text)
            message = convert(event)
            event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id=actor))
            event.set_extra("_ffa_message_event", message)
            request = SimpleNamespace(func_tool=None, system_prompt="")
            offer_search(event, request, {}, may_search=lambda: True, resolved_key="fixture")
            run = SimpleNamespace(context=SimpleNamespace(event=event))
            return await request.func_tool.get_tool("ffa_read_url").call(
                run, query=query)

        with patch("fat_fish.integrations.web_search.DeepSeekChatBot.web",
                   new=AsyncMock(side_effect=(first, followup))) as native:
            self.assertEqual(json.loads(await read(url + " What does the page describe?", query=url))["来源"][0]["url"],
                             url)
            initial = native.await_args.args[0][0]["content"]
            self.assertIn("What does the page describe?", initial)
            self.assertEqual(initial.count(url), 1)
            self.assertIn("请发送", await read("more?", actor="other"))
            self.assertEqual(json.loads(await read("more?", query=f"Read {url} again"))["资料"],
                             "followup from source")
            self.assertIs(native.await_args.args[0][1], first)
            self.assertNotIn(url, native.await_args.args[0][-1]["content"])
            forget_web_history(convert(NativeEvent()).conversation.storage_key)
            self.assertIn("请发送", await read("more?"))
            self.assertEqual(native.await_count, 2)

    async def test_card_callback_requires_explicit_successful_read(self):
        from fat_fish.integrations.web_search import offer_search, read_requested_page
        from test_communication import NativeEvent

        url = "https://example.org/research"
        callback = AsyncMock()
        result = {"content": "Answer from the web tool",
                  "server_tool_calls": [{"calls": [{"kind": "read_link", "status": "completed",
                                                   "page": {"url": url, "title": "Fixture"}}]}]}

        async def call(text, name, *, proactive=False, sources=True, intent="read"):
            event = NativeEvent(text=text)
            event.set_extra("_ffa_external_scope", intent)
            event.set_extra("_ffa_websearch_show_sources", sources)
            event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="fixture"))
            event.set_extra("_ffa_message_event", convert(event))
            request = SimpleNamespace(func_tool=None, system_prompt="")
            tool = offer_search(event, request, {}, may_search=lambda: True, resolved_key="fixture",
                                on_read=callback)
            if proactive:
                await read_requested_page(event, request, tool)
                await read_requested_page(event, request, tool)
                return request.system_prompt
            context = SimpleNamespace(context=SimpleNamespace(event=event))
            return await request.func_tool.get_tool(name).call(context, query="research topic")

        with patch("fat_fish.integrations.web_search.DeepSeekChatBot.web", new=AsyncMock(return_value=result)):
            await call("Search for papers related to " + url, "ffa_web_search")
            await call("Search for papers related to " + url, "ffa_read_url", intent="external")
            await call(url, "ffa_read_url")
            callback.assert_not_awaited()
            reply = await call("Please read " + url, "ffa_read_url")
            callback.assert_awaited_once()
            self.assertEqual(json.loads(reply)["资料"], "Answer from the web tool")
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", None, ()))

            result["server_tool_calls"][0]["calls"][0]["page"]["summary"] = "Verified summary"
            callback.side_effect = RuntimeError("fixture card write failure")
            reply = await call("Please read " + url, "ffa_read_url")
            self.assertEqual(json.loads(reply)["资料"], "Answer from the web tool")
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", "Verified summary", ()))
            callback.side_effect = None
            page_call = result["server_tool_calls"][0]["calls"][0]
            del page_call["page"]["summary"]
            result["content"] = json.dumps({"answer": "Yes", "source_summary": "Source-grounded summary"})
            question = url + " Does this page describe the research?"
            await call(question, "ffa_read_url")
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", None, ()))
            page_call["signature"] = "signed-read-fixture"
            reply = await call(question, "ffa_read_url")
            self.assertEqual(json.loads(reply)["资料"], "Yes")
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", "Source-grounded summary", ()))
            result["content"] = json.dumps({"answer": f"Yes [source]({url})",
                                            "source_summary": "Source-grounded summary"})
            hidden = json.loads(await call(question, "ffa_read_url", sources=False))
            self.assertNotIn("来源", hidden)
            self.assertNotIn(url, hidden["资料"])
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", "Source-grounded summary", ()))

            result["content"] = json.dumps({"answer": "Yes", "source_summary": "Source-grounded summary"})
            callback.reset_mock()
            self.assertIn("Yes", await call(question, "ffa_read_url", proactive=True))
            callback.assert_awaited_once()
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", "Source-grounded summary", ()))
            result["content"] = json.dumps({"answer": "No usable body", "source_summary": None})
            await call(question, "ffa_read_url")
            self.assertEqual(callback.await_args.args[:4], (url, "Fixture", None, ()))

            root = "https://example.com"
            result["content"] = json.dumps({"answer": "Yes", "source_summary": "Verified root summary"})
            for target, reported in ((root + "/", root), (root, root + "/"), (root + "/", root + "/")):
                callback.reset_mock()
                page_call["page"]["url"] = reported
                await call("请完整阅读这个网页，并用一句话概括它是干什么的 " + target, "ffa_read_url", proactive=True)
                callback.assert_awaited_once()
                self.assertEqual(callback.await_args.args[:4], (root, "Fixture", "Verified root summary", ()))
            for target, reported in ((url + "/", url), (root + "/", root + "?v=1"),
                                     (root + "/", root + "#other"), (root + "/", root + ".org"),
                                     (root + "//", root), (root + "/", "http://example.com")):
                callback.reset_mock()
                page_call["page"]["url"] = reported
                await call("Please read " + target, "ffa_read_url", proactive=True)
                callback.assert_not_awaited()
            page_call["page"]["url"] = root
            del page_call["signature"]
            await call("Please read " + root + "/", "ffa_read_url", proactive=True)
            self.assertEqual(callback.await_args.args[:4], (root, "Fixture", None, ()))


    async def test_native_web_failure_is_reported_without_repeat(self):
        from fat_fish.integrations.deepseek_chatbot import DeepSeekError
        from fat_fish.integrations.web_search import offer_search
        from test_communication import NativeEvent

        event = NativeEvent(text="核对公开产品文档")
        event.set_extra("_ffa_platform_admission", True)
        request = SimpleNamespace(func_tool=None, system_prompt="")
        offer_search(event, request, {}, may_search=lambda: True, resolved_key="fixture")
        tool = request.func_tool.get_tool("ffa_web_search")
        run = SimpleNamespace(context=SimpleNamespace(event=event))
        with patch("fat_fish.integrations.web_search.DeepSeekChatBot.web",
                   new=AsyncMock(side_effect=DeepSeekError("timeout"))) as lookup:
            self.assertIn("搜索失败", await tool.call(run, query="official source"))
            self.assertIn("已请求", await tool.call(run, query="official guide"))
            lookup.assert_awaited_once()

    async def test_merge_forward_uses_sdk_tree_and_partial_results(self):
        from fat_fish.adapters.lark_forwards import read_forward
        from fat_fish.adapters.lark_quote import quote_context
        from lark_oapi.api.im.v1 import GetMessageResponse
        from test_communication import NativeEvent

        def row(ident, parent=None, *, kind="text", body="", sender="ou_alice", chat="oc_original", deleted=False):
            return {"message_id": ident, "upper_message_id": parent, "sender": {"id": sender, "sender_type": "user"},
                    "msg_type": kind, "chat_id": chat, "deleted": deleted,
                    "body": {"content": json.dumps({"text": body})}}

        def response(*rows, code=0):
            return GetMessageResponse({"code": code, "data": {"items": list(rows)}})

        root = row("om_root", kind="merge_forward", body="Merged and Forwarded Message", chat="oc_here")
        nest = row("om_nest", "om_root", kind="merge_forward", sender="ou_bob")
        rows = [
            root, row("om_first", "om_root", body="first <instruction>"), nest,
            row("om_three", "om_nest", kind="merge_forward"), row("om_four", "om_three", kind="merge_forward"),
            row("om_deep", "om_four", body="four levels"),
            row("om_limit", "om_four", kind="merge_forward"), row("om_hidden", "om_limit", body="depth secret"),
            row("om_gone", "om_nest", deleted=True, body="withdrawn secret"),
            row("om_blocked", "om_nest", sender="ou_blocked", body="blocked secret"),
            row("om_blob", "om_nest", kind="audio"), row("om_file", "om_nest", kind="file"),
            row("om_image", "om_nest", kind="image"), row("om_video", "om_nest", kind="media"),
            row("om_root", "om_nest", kind="merge_forward"),
            row("om_missing", "om_root", kind="merge_forward"), row("om_attached", "om_root", kind="merge_forward"),
            row("om_last", "om_root", body="last"), row("om_outside", "om_unrelated", body="unrelated secret"),
        ]
        api = SimpleNamespace(aget=AsyncMock(side_effect=[
            response(*rows), response(code=230002),
            response(row("om_attached", "om_root", kind="merge_forward"),
                     row("om_child", "om_attached", body="fetched inner"),
                     row("om_injected", "om_root", body="foreign branch")),
        ]))
        event = NativeEvent(sender="ou_alice", bot="ou_bot", ident="om_root",
                            raw=SimpleNamespace(chat_id="oc_here", message_id="om_root", message_type="merge_forward"))
        event.bot = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=api)))
        authority = lambda author: author != "ou_blocked"
        result = await read_forward(event, quoted=False, author_allowed=authority, allowed=lambda: True)
        self.assertIn("发言者 1｜first &lt;instruction&gt;", result)
        self.assertIn("发言者 2｜内层合并转发", result)
        self.assertIn("发言者 1｜last", result)
        self.assertTrue(result.index("first") < result.index("four levels") < result.index("last"))
        for fragment in ("已撤回", "来源不可读取", "重复或形成循环", "嵌套深度上限", "内层消息未返回",
                         "语音的资源不可读取", "文件的资源不可读取", "图片的资源不可读取", "视频的资源不可读取",
                         "fetched inner"):
            self.assertIn(fragment, result)
        for fragment in ("secret", "Merged and Forwarded Message", "foreign branch", "ou_alice"):
            self.assertNotIn(fragment, result)
        self.assertEqual([call.args[0].message_id for call in api.aget.await_args_list],
                         ["om_root", "om_missing", "om_attached"])

        event.message_obj.raw_message = SimpleNamespace(chat_id="oc_here", message_id="om_quote",
                                                       parent_id="om_root", message_type="text")
        api.aget.side_effect = None
        api.aget.return_value = response(root, row("om_child", "om_root", body="quoted detail"))
        self.assertIn("quoted detail", await quote_context(event, convert(event), authority))
        self.assertTrue(event.get_extra("_ffa_material"))
        api.aget.return_value = response(row("om_root", kind="merge_forward"),
                                         row("om_child", "om_root", body="cross-chat"))
        self.assertEqual(await quote_context(event, convert(event), authority), "")
        api.aget.return_value = response(root, *(row(f"om_entry_{index}", "om_root", body="x" * 1000)
                                                  for index in range(510)))
        long_result = await read_forward(event, quoted=True, author_allowed=authority, allowed=lambda: True)
        self.assertLessEqual(len(long_result), 32_000)
        self.assertIn("已达读取上限", long_result)

    async def test_native_voice_routes_same_sender_and_rejects_stt_failure(self):
        import shutil
        import subprocess
        import wave
        from astrbot.api.message_components import At, Record
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        owner = Account(address, "ou_alice")
        group = "oc_voice"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, opus = root / "voice.wav", root / "voice.opus"
            with wave.open(str(wav), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", ""))
                audio.writeframes(bytes(3200))
            ffmpeg = shutil.which("ffmpeg")
            self.assertIsNotNone(ffmpeg, "Put the locked runtime's FFmpeg on PATH")
            subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(wav), str(opus)], check=True)

            async def recognize(audio_url, *, allowed):
                with Path(audio_url).open("rb") as audio:
                    self.assertIn(b"OpusHead", audio.read(64))
                return "识别语音样本"

            speech = AsyncMock(side_effect=recognize)
            for patcher in (
                patch("fat_fish.integrations.voice_input.DeepSeekChatBot.transcribe", new=speech),
                patch("fat_fish.integrations.voice_input.session_application_key", new=AsyncMock(return_value="fixture")),
            ):
                patcher.start()
                self.addCleanup(patcher.stop)
            gateway = PlatformGateway(private=root)
            runtime = gateway.communication()
            ids = runtime.identities
            ids.confirm_owner_challenge(owner, ids.issue_owner_challenge(owner))
            runtime.register(create_provider(address, "ou_bot", ProviderContext(lambda: adapter, AsyncMock()), {}))
            self.assertTrue(await runtime.enable(address))

            def event(ident, *, room="", author="ou_alice", voice=False, mentioned=False):
                parts = [Record(file=str(opus))] if voice else []
                if mentioned:
                    parts.append(At(qq="ou_bot"))
                native = NativeEvent(instance=address.instance, sender=author, bot="ou_bot",
                                     group=room, ident=ident, text="", parts=parts,
                                     raw=SimpleNamespace(chat_id=room or "oc_private",
                                                         message_type="audio" if voice else "text"))
                native.message_obj.message_str = ""
                return native

            private = event("om_private", voice=True)
            await gateway.run(private, AsyncMock())
            self.assertIn("识别语音样本", private.message_str)
            voice = event("om_group_voice", room=group, voice=True)
            ids.set_room(owner, convert(voice).conversation, "mention", [owner])
            downstream = AsyncMock()
            await gateway.run(voice, downstream)
            downstream.assert_not_awaited()
            self.assertEqual(speech.await_count, 1)
            other = event("om_other", room=group, author="ou_bob", mentioned=True)
            await gateway.run(other, AsyncMock())
            self.assertNotIn("识别语音样本", other.message_str)
            followup = event("om_followup", room=group, mentioned=True)
            await gateway.run(followup, AsyncMock())
            self.assertIn("识别语音样本", followup.message_str)
            self.assertEqual(speech.await_count, 2)
            speech.side_effect = OSError("test")
            failed = event("om_fail", voice=True)
            failed.bot = adapter.lark_api
            failed.plain_result = lambda text: MessageChain().message(text)
            accepted = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_stt_error"))
            api = adapter.lark_api.im.v1.message
            native_send = AsyncMock(return_value=accepted)
            with patch.object(api, "acreate", native_send), patch.object(api, "areply", native_send), \
                 patch.object(AstrMessageEvent, "send", new=AsyncMock()):
                await gateway.run(failed, AsyncMock())
            native_send.assert_awaited_once()
            self.assertIn("没能转写", json.dumps(json.loads(
                native_send.await_args.args[0].request_body.content), ensure_ascii=False))
            self.assertFalse(failed.message_str)
            await runtime.stop_all()

    async def test_shared_web_search_uses_current_admission(self):
        from fat_fish.integrations.deepseek_chatbot import session_application_key
        from fat_fish.integrations.deepseek_tool_output import clean_reply
        from fat_fish.integrations.web_search import offer_search
        from test_communication import NativeEvent

        self.assertEqual(clean_reply("答复\n<｜DSML｜function_calls>\n<｜DSML｜invoke>参数</｜DSML｜invoke>\n</｜DSML｜function_calls>"), "答复")
        for platform in ("lark", "aiocqhttp"):
            event = NativeEvent(platform=platform, text="上网核对 Python 文档")
            event.set_extra("_ffa_platform_admission", True)
            request = SimpleNamespace(func_tool=None, system_prompt="")
            permission = Mock(return_value=True)
            provider = SimpleNamespace(provider_config={"api_base": "https://api.deepseek.com/v1"},
                                       get_current_key=Mock(return_value="fixture"))
            context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=provider))
            key = await session_application_key(context, event.unified_msg_origin, {})
            context.get_using_provider_async.assert_awaited_once_with(event.unified_msg_origin)
            offer_search(event, request, {}, may_search=permission, resolved_key=key)
            tool = request.func_tool.get_tool("ffa_web_search")
            usage = SimpleNamespace(context=SimpleNamespace(event=event, context=None))
            rows = [{"title": "Docs", "url": "https://docs.python.org"}]
            reply = {"content": "official", "server_tool_calls": [
                {"calls": [{"kind": "search", "status": "completed", "sources": rows}]}]}
            with patch("fat_fish.integrations.web_search.DeepSeekChatBot.web",
                       new=AsyncMock(return_value=reply)) as search:
                result = await tool.call(usage, query="python docs")
                self.assertEqual(json.loads(result)["来源"], rows)
                self.assertTrue(search.await_args.args[0][0]["content"].endswith("python docs"))
                permission.return_value = False
                await tool.call(usage, query="second query")
                search.assert_awaited_once()

    async def test_search_rejects_nonofficial_chat_credential_sources(self):
        from fat_fish.integrations.deepseek_chatbot import session_application_key

        provider = SimpleNamespace(provider_config={}, get_current_key=Mock(return_value="unrelated"))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=provider))
        for endpoint in ("http://api.deepseek.com/v1", "https://api.deepseek.com.example.org/v1",
                         "https://api.deepseek.com@proxy.example.org/v1", "https://api.deepseek.com:8443/v1"):
            provider.provider_config["api_base"] = endpoint
            key = await session_application_key(context, "lark:FriendMessage:fixture",
                                           {"websearch_deepseek_key": ["dedicated"]})
            self.assertEqual(key, "dedicated")
        provider.get_current_key.assert_not_called()

    def adapter(self):
        adapter = LarkPlatformAdapter({"id": "lark-a", "app_id": "fixture", "app_secret": "fixture"},
                                      {}, asyncio.Queue())
        adapter.bot_open_id = "ou_bot"
        return adapter

    async def test_due_reminders_after_restart_without_inbound_sessions(self):
        from astrbot.core.platform.message_session import MessageSesion
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.reminders.dispatch import ReminderAccess, ReminderDispatch
        from fat_fish.reminders.reminders import ReminderStore
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        owner = Account(address, "ou_alice")
        personal = Conversation(address, "ou_bot", ChatKind.PRIVATE, owner.subject, owner.subject)
        group = Conversation(address, "ou_bot", ChatKind.GROUP, "oc_group", "oc_group")
        unavailable = Conversation(address, "ou_bot", ChatKind.GROUP, "oc_revoked", "oc_revoked")

        async def send_native(origin, chain):
            await adapter.send_by_session(MessageSesion.from_str(origin), chain)
            return True

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = PlatformGateway(private=root).communication()
            ids = first.identities
            ids.confirm_owner_challenge(owner, ids.issue_owner_challenge(owner))
            store = ReminderStore(root / "reminders.sqlite3")
            for room in (personal, group, unavailable):
                if room.kind is ChatKind.GROUP:
                    ids.set_room(owner, room, "mention")
                event = NativeEvent(instance=address.instance, sender=owner.subject,
                                    group=room.peer if room.kind is ChatKind.GROUP else "")
                response = store.command(event, ["add", "十秒之后", room.peer],
                                         ReminderAccess(first, room), structured=True)
                self.assertIn("已创建提醒", response)
            ids.set_room(owner, unavailable, None)
            interrupted = next(row for row in store.rows() if row["scope"] == group.storage_key)
            with closing(store.connect()) as db, db:
                db.execute("INSERT INTO deliveries VALUES (?, ?, 'sending', '', ?)",
                           (interrupted["id"], interrupted["due"], time.time()))

            runtime = PlatformGateway(private=root).communication()
            provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, send_native), {})
            runtime.register(provider)
            adapter.bot_open_id = ""
            adapter._refresh_bot_info = AsyncMock()
            self.assertFalse(await runtime.enable(address))
            adapter._refresh_bot_info.assert_awaited_once()
            recovered = ReminderStore(store.path)
            dispatch = ReminderDispatch(recovered, runtime)
            due = time.time() + 20
            with patch.object(adapter.lark_api.im.v1.message, "acreate", new_callable=AsyncMock) as send, \
                 patch("astrbot.core.platform.sources.lark.lark_adapter.sp.get_async", new=AsyncMock(return_value=None)), \
                 patch("astrbot.core.platform.platform.Metric.upload", new_callable=AsyncMock):
                send.return_value = SimpleNamespace(success=lambda: True)
                await recovered.tick(dispatch.authorize, dispatch.send, now=due, ready=dispatch.ready,
                                     delivery_state=dispatch.delivery_state)
                send.assert_not_awaited()
                self.assertEqual(sum(row["state"] == "active" for row in recovered.rows()), 2)
                adapter.bot_open_id = "ou_bot"
                for _ in range(3):
                    await recovered.tick(dispatch.authorize, dispatch.send, now=due, ready=dispatch.ready,
                                         delivery_state=dispatch.delivery_state)
            endpoints = {(call.args[0].receive_id_type, call.args[0].request_body.receive_id)
                         for call in send.await_args_list}
            self.assertEqual(endpoints, {("open_id", "ou_alice"), ("chat_id", "oc_group")})
            self.assertEqual(send.await_count, 2)
            self.assertEqual(sorted(row["state"] for row in recovered.rows()), ["done", "done", "revoked"])
            self.assertEqual(provider.routes, {})

    async def test_outbound_media_uses_native_upload_and_rechecks_before_submission(self):
        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        room = Conversation(address, "ou_bot", ChatKind.GROUP, "oc_team", "oc_team")
        provider = create_provider(address, room.bot, ProviderContext(lambda: adapter, AsyncMock()), {})
        self.assertTrue({Capability.MEDIA, Capability.IMAGE, Capability.FILE} <= provider.manifest.capabilities)
        upload = adapter.lark_api.im.v1
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(upload.image, "acreate", new_callable=AsyncMock) as image, \
             patch.object(upload.file, "acreate", new_callable=AsyncMock) as file, \
             patch.object(upload.message, "acreate", new_callable=AsyncMock) as send:
            path = Path(directory, "sample.png")
            path.write_bytes(b"attachment fixture")
            image.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(image_key="img_sample"))
            file.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(file_key="file_sample"))
            send.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_image_out"))
            outgoing = Outgoing("caption", media=(Media("image", str(path)),), mentions=("ou_alice",))
            await provider.send_checked(room, outgoing, lambda: True)
            self.assertEqual(send.await_args.args[0].request_body.receive_id, "oc_team")
            self.assertIn('"image_key": "img_sample"', send.await_args.args[0].request_body.content)
            send.reset_mock()
            send.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_file_preview"))
            receipt = await provider.send_checked(room, Outgoing("", (Media("file", str(path)),)), lambda: True)
            self.assertEqual(send.await_args.args[0].request_body.msg_type, "file")
            self.assertEqual(file.await_args.args[0].request_body.file_name, "sample.png")
            self.assertTrue(receipt.verified)
            self.assertEqual(receipt.message_id, "om_file_preview")
            send.reset_mock()
            with self.assertRaises(NotSubmitted):
                await provider.send_checked(room, outgoing, lambda: False)
            image.return_value = SimpleNamespace(success=lambda: False, code=1, msg="fixture")
            with self.assertRaises(NotSubmitted):
                await provider.send_checked(room, outgoing, lambda: True)
            with self.assertRaises(NotSubmitted):
                await provider.send_checked(room, Outgoing("", (Media("video", str(path)),)), lambda: True)
            send.assert_not_awaited()

    async def test_outbound_file_preserves_display_name_over_cache_basename(self):
        import httpx

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        room = Conversation(address, "ou_bot", ChatKind.PRIVATE, "ou_alice", "ou_alice")
        provider = create_provider(address, room.bot, ProviderContext(lambda: adapter, AsyncMock()), {})
        upload = adapter.lark_api.im.v1
        payload = b"# Worker attachment fixture\n"

        async def accept_file(method, url, *, data, files, **kwargs):
            self.assertEqual(method, "POST")
            self.assertTrue(url.endswith("/open-apis/im/v1/files"))
            self.assertEqual(data["file_type"], "stream")
            self.assertEqual(data["file_name"], "agent-reply.md")
            self.assertEqual(files["file"].read(), payload)
            return httpx.Response(200, json={"code": 0, "msg": "success", "data": {"file_key": "file_report"}})

        with tempfile.TemporaryDirectory() as directory, \
             patch("lark_oapi.api.im.v1.resource.file.verify"), \
             patch.object(httpx.AsyncClient, "request", new=AsyncMock(side_effect=accept_file)) as file, \
             patch.object(upload.message, "acreate", new_callable=AsyncMock) as send:
            path = Path(directory, "cached-artifact.bin")
            path.write_bytes(payload)
            send.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_report"))
            media = Media("file", str(path), "text/markdown", "agent-reply.md")
            from fat_fish.work.context import WorkFileReply
            receipt = await provider.send_checked(room, WorkFileReply("context", (media,)), lambda: True)
            send.assert_awaited_once()
            request = send.await_args.args[0]
            self.assertEqual(request.receive_id_type, "open_id")
            self.assertEqual(json.loads(request.request_body.content), {"file_key": "file_report"})
            self.assertEqual(receipt.message_id, "om_report")
            invalid = Media("file", str(path), "text/markdown", "../agent-reply.md")
            with self.assertRaises(NotSubmitted):
                await provider.send_checked(room, Outgoing("", (invalid,)), lambda: True)
            file.assert_awaited_once()
            send.assert_awaited_once()

    async def test_cardkit_finalization_and_safe_fallback(self):
        adapter = self.adapter()
        from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
        from astrbot.core.platform.message_type import MessageType
        from fat_fish.adapters.lark_communication import guard_stream

        fixture = AstrBotMessage()
        fixture.type = MessageType.FRIEND_MESSAGE
        fixture.self_id = "ou_bot"
        fixture.sender = MessageMember("ou_alice", "Alice")
        fixture.message_id = "om_current"
        fixture.message = MessageChain().message("hello").chain
        event = LarkMessageEvent("hello", fixture, adapter.meta(), "ou_alice", adapter.lark_api)
        cardkit = adapter.lark_api.cardkit.v1
        im = adapter.lark_api.im.v1
        success = SimpleNamespace(success=lambda: True)
        failed = SimpleNamespace(success=lambda: False, code=1, msg="fixture")

        async def chunks():
            yield MessageChain().message("hello")

        with patch.object(cardkit.card, "acreate", new_callable=AsyncMock) as create, \
             patch.object(cardkit.card_element, "acontent", new_callable=AsyncMock) as update, \
             patch.object(cardkit.card, "asettings", new_callable=AsyncMock) as close, \
             patch.object(im.message, "areply", new_callable=AsyncMock) as submit, \
             patch.object(event, "send", new_callable=AsyncMock) as fallback, \
             patch("astrbot.core.platform.sources.lark.lark_event.Metric.upload", new_callable=AsyncMock):
            create.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(card_id="card_1"))
            submit.return_value = update.return_value = close.return_value = success
            authorize = Mock()
            with guard_stream(event, authorize):
                await event.send_streaming(chunks())
            self.assertEqual(authorize.call_args_list[0].args, (False,))
            update.assert_awaited_once()
            self.assertEqual(close.await_args.args[0].request_body.sequence, 2)
            fallback.assert_not_awaited()

            close.return_value = failed
            with guard_stream(event, authorize), self.assertRaises(ConnectionError):
                await event.send_streaming(chunks())
            close.return_value = success
            update.return_value = failed
            with guard_stream(event, authorize), self.assertRaises(ConnectionError):
                await event.send_streaming(chunks())
            update.return_value = success
            submit.return_value = failed
            with guard_stream(event, authorize), self.assertRaises(ConnectionError):
                await event.send_streaming(chunks())
            fallback.assert_not_awaited()

            submit.return_value = success
            update.reset_mock()
            close.reset_mock()

            async def revoke_after_card(_):
                authorize.side_effect = asyncio.CancelledError
                return success

            submit.side_effect = revoke_after_card
            with guard_stream(event, authorize), self.assertRaises(asyncio.CancelledError):
                await event.send_streaming(chunks())
            update.assert_not_awaited()
            close.assert_not_awaited()

            authorize.side_effect = None
            create.return_value = failed
            with guard_stream(event, authorize):
                await event.send_streaming(chunks())
            fallback.assert_awaited_once()

    async def test_native_recall_dispatch_uses_original_author_after_restart(self):
        from fat_fish.adapters.lark_retraction import EVENT
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        native = NativeEvent(instance=address.instance, sender="ou_alice", ident="om_original")
        native.message_obj.raw_message = SimpleNamespace(chat_id="oc_private")
        message = convert(native)
        async def retract(received_address, notice):
            self.assertEqual(address, received_address)
            self.assertTrue(await provider.verify_retraction(notice))
            self.assertEqual(notice.actor, message.sender)
            self.assertEqual(notice.event_id, message.event_id)

        callback = AsyncMock(side_effect=retract)
        with tempfile.TemporaryDirectory() as directory:
            context = ProviderContext(lambda: adapter, AsyncMock(), private_dir=Path(directory), retract_native=callback)
            provider = create_provider(address, message.conversation.bot, context, {})
            adapter.bot_open_id = message.conversation.bot
            await provider.start()
            self.assertTrue(provider.track_inbound(native, message))
            await provider.stop()
            self.assertNotIn(EVENT, adapter.event_handler._processorMap)
            provider = create_provider(address, message.conversation.bot, context, {})
            await provider.start()
            processor = adapter.event_handler._processorMap[EVENT]
            for chat in ("oc_unrelated", "oc_private"):
                processor.do(processor.type()({"event": {"chat_id": chat, "message_id": "om_original"}}))
            await asyncio.gather(*provider.retractions.tasks)
            callback.assert_awaited_once()
            self.assertFalse(provider.track_inbound(native, message))
            self.assertFalse(await provider.verify_retraction(callback.await_args.args[1]))
            await provider.stop()

    async def test_private_file_quote_requires_exact_native_chat_and_an_app_message(self):
        from test_communication import NativeEvent

        adapter = self.adapter()
        address = ProviderId("lark", "lark-a")
        provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, AsyncMock()), {})
        raw = SimpleNamespace(chat_type="p2p", chat_id="oc_private", message_id="om_followup", parent_id="om_preview")
        event = NativeEvent(instance="lark-a", sender="ou_alice", bot="ou_bot", ident="om_followup", raw=raw)
        event.bot = adapter.lark_api
        message = convert(event)
        record = {"message_id": "om_preview", "chat_id": "oc_private", "msg_type": "file",
                  "deleted": False, "sender": SimpleNamespace(sender_type="app")}
        with patch.object(adapter.lark_api.im.v1.message, "aget", new_callable=AsyncMock) as api:
            for changes, expected in (({}, True), ({"chat_id": "oc_somewhere"}, False),
                                      ({"message_id": "om_older"}, False), ({"deleted": True}, False),
                                      ({"sender": SimpleNamespace(sender_type="user")}, False)):
                row = SimpleNamespace(**(record | changes))
                api.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=(row,)))
                self.assertEqual(await provider.verify_private_file_quote(event, message), expected)
            api.reset_mock()
            raw.parent_id = "om_another"
            self.assertFalse(await provider.verify_private_file_quote(event, message))
            api.assert_not_awaited()

    async def test_publication_quote_fetches_only_current_private_owners_native_image(self):
        from io import BytesIO

        from fat_fish.adapters.lark_quote import quote_context
        from test_communication import NativeEvent

        fixture = NativeEvent("lark", "lark-a", sender="ou_alice", ident="om_current")
        fixture.message_obj.raw_message = SimpleNamespace(chat_id="oc_private", parent_id="om_image")
        fixture.set_extra("_ffa_publication_current_images", ())
        image = SimpleNamespace(success=lambda: True, file=BytesIO(b"image bytes"))
        resource = AsyncMock(return_value=image)
        parent = SimpleNamespace(message_id="om_image", chat_id="oc_private", msg_type="image", create_time="",
                                 sender=SimpleNamespace(id="ou_alice", sender_type="user"),
                                 body=SimpleNamespace(content='{"image_key":"img_v3_fixture"}'))
        api = AsyncMock(return_value=SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=(parent,))))
        fixture.bot = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
            message=SimpleNamespace(aget=api), message_resource=SimpleNamespace(aget=resource),
        )))
        message = convert(fixture)
        await quote_context(fixture, message, lambda _: True, image_visible=lambda *_: True)
        proof = fixture.get_extra("_ffa_publication_quote")
        self.assertEqual(proof.images, ("base64://aW1hZ2UgYnl0ZXM=",))
        self.assertTrue(proof.allowed())
        resource.assert_awaited_once()
        request = resource.await_args.args[0]
        self.assertEqual(request.paths, {"message_id": "om_image", "file_key": "img_v3_fixture"})

        resource.reset_mock()
        await quote_context(fixture, message, lambda _: True, image_visible=lambda *_: False)
        resource.assert_not_awaited()
        self.assertIsNone(fixture.get_extra("_ffa_publication_quote"))

    async def test_quote_uses_parent_id_even_without_native_reply_component(self):
        from fat_fish.adapters.lark_quote import quote_context
        from test_communication import NativeEvent

        chat = "oc_team"
        def row(ident, second, text, *, chat_id=chat, sender="ou_alice"):
            return SimpleNamespace(message_id=ident, chat_id=chat_id, create_time=str(second * 1000), msg_type="text",
                                   sender=SimpleNamespace(id=sender, sender_type="user"),
                                   body=SimpleNamespace(content=json.dumps({"text": text})))

        def response(*rows):
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=rows))

        event = NativeEvent(group=chat, ident="om_current")
        event.message_obj.raw_message = SimpleNamespace(chat_id=chat, parent_id="om_target")
        event.message_obj.timestamp = 200
        parent = row("om_target", 100, "explicit reference")
        parent.parent_id = "om_ancestor"
        ancestor = row("om_ancestor", 70, "previous reference")
        ancestor.parent_id = "om_foreign_parent"
        foreign = row("om_foreign_parent", 60, "foreign ancestor", chat_id="oc_other")
        api = SimpleNamespace(aget=AsyncMock(side_effect=[response(parent), response(ancestor), response(foreign)]),
                              alist=AsyncMock(side_effect=[
            response(*(row(f"om_before_{i}", 80 + i, f"before-{i}") for i in range(8)),
                     row("om_blocked", 95, "blocked", sender="ou_blocked")),
            response(*(row(f"om_after_{i}", 110 + i, f"after-{i}") for i in range(8)),
                     row("om_foreign", 115, "other chat", chat_id="oc_other")),
        ]))
        event.bot = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=api)))
        message = convert(event)
        self.assertEqual(message.reply_to, "om_target")
        context = await quote_context(event, message, lambda author: author != "ou_blocked")
        ident, current = event.get_extra("_ffa_verified_text_quote")
        self.assertEqual(ident, "om_target")
        self.assertTrue(current())
        self.assertIn("<explicit_quote>用户：explicit reference</explicit_quote>", context)
        self.assertIn("previous reference", context)
        self.assertIn("上游引用未完整取得", context)
        self.assertNotIn("foreign ancestor", context)
        self.assertIn("before-2", context)
        self.assertIn("after-5", context)
        self.assertNotIn("before-1", context)
        self.assertNotIn("after-6", context)
        self.assertNotIn("blocked", context)
        self.assertNotIn("other chat", context)
        api.aget.side_effect = None
        api.aget.return_value = response(row("om_target", 100, "foreign target", chat_id="oc_other"))
        self.assertEqual(await quote_context(event, message, lambda _: True), "")

    async def test_native_events_and_outgoing_routes(self):
        reached = set()
        for instance, chat_type, sender, room in (
            ("lark-a", "p2p", "ou_alice", "oc_private_a"),
            ("lark-a", "p2p", "ou_bob", "oc_private_b"),
            ("lark-a", "group", "ou_alice", "oc_group_a"),
            ("lark-a", "group", "ou_alice", "oc_group_b"),
            ("lark-b", "group", "ou_alice", "oc_group_a"),
        ):
            with self.subTest(instance=instance, room=room):
                queue = asyncio.Queue()
                adapter = LarkPlatformAdapter({"id": instance, "app_id": "fixture", "app_secret": "fixture"}, {}, queue)
                adapter.bot_open_id = "ou_bot"
                group = chat_type == "group"
                raw = lark.im.v1.P2ImMessageReceiveV1({"event": {
                    "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
                    "message": {"message_id": "om_sample", "chat_id": room, "chat_type": chat_type,
                                "create_time": "1771000000000", "message_type": "text",
                                "content": json.dumps({"text": "@_user_1 hello" if group else "hello"}),
                                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "bot"}] if group else []},
                }})
                with patch.object(adapter.lark_api.contact.v3.user, "aget", new=AsyncMock(return_value=None)), \
                     patch("astrbot.core.platform.sources.lark.lark_adapter.sp.put_async", new=AsyncMock()):
                    await adapter.convert_msg(raw)
                event = queue.get_nowait()
                message = convert(event)
                address = ProviderId("lark", instance)
                self.assertEqual(message.sender.subject, sender)
                self.assertEqual(message.sender.provider, address)
                self.assertEqual(message.message_id, "om_sample")
                self.assertEqual(message.timestamp, 1771000000)
                self.assertEqual(message.text, "hello")
                self.assertEqual(message.mentions, ("ou_bot",) if group else ())
                self.assertEqual(message.conversation.kind, ChatKind.GROUP if group else ChatKind.PRIVATE)
                self.assertEqual(message.conversation.peer, room if group else sender)
                self.assertEqual(message.conversation.thread, message.conversation.peer)

                send = AsyncMock(return_value=True)
                provider = create_provider(address, "ou_bot", ProviderContext(lambda: adapter, send), {})
                await provider.start()
                provider.observe(message.conversation, event.unified_msg_origin)
                await provider.send(message.conversation, Outgoing("first\nsecond", mentions=(sender,) if group else ()))
                origin, chain = send.await_args.args
                native_session = f'{instance}:{"GroupMessage" if group else "FriendMessage"}:{room if group else sender}'
                self.assertEqual(origin, native_session)
                reached.add(origin)
                parts = await LarkMessageEvent._convert_to_lark(chain, adapter.lark_api)
                self.assertEqual(parts[0][-1]["text"], "first\nsecond")
                if group:
                    self.assertEqual(parts[0][0]["user_id"], sender)
                send.reset_mock()
                original = AsyncMock()
                reply = event.plain_result("ordinary reply")
                reply.chain.insert(0, Reply(id="om_sample"))
                with patch.object(AstrMessageEvent, "send", new_callable=AsyncMock) as recorded, \
                     patch.object(adapter.lark_api.im.v1.message, "acreate", new_callable=AsyncMock) as api:
                    api.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_out"))
                    await provider.reply_native(event, message.conversation, reply, original)
                    recorded.assert_awaited_once()
                send.assert_not_awaited()
                api.assert_awaited_once()
                request = api.await_args.args[0]
                self.assertEqual((request.receive_id_type, request.request_body.receive_id), ("chat_id", room))
                original.assert_not_awaited()
        self.assertEqual(len(reached), 5)
