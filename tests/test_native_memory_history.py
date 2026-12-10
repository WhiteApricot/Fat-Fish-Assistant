"""Exercise FFA augmentation with the pinned AstrBot runner and persistent history."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import test_memory_gateway
from fat_fish.memory.runtime import Evidence

try:
    from astrbot.core.agent.message import Message, ToolCall
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import InternalAgentSubStage
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    ProviderRequest = None


@unittest.skipIf(ProviderRequest is None, "Requires pinned AstrBot test runtime")
class NativeMemoryHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_sender_followup_skips_a_superseded_read_runner(self):
        from unittest.mock import Mock, patch

        from astrbot.core.pipeline.process_stage import follow_up
        from fat_fish.gateway.chat_turn import ChatTurns
        from test_communication import NativeEvent, convert

        first = NativeEvent(platform="aiocqhttp", sender="31", ident="read-link", text="https://www.bilibili.com/opus/123")
        latest = NativeEvent(platform="aiocqhttp", sender="31", ident="read-question", text="它讲了什么？")
        latest.get_message_str = lambda: latest.message_str
        loop = asyncio.get_running_loop()
        turns = ChatTurns()
        registered = asyncio.Event()

        async def first_turn():
            turns.admit(turns.receive(convert(first), first, loop.time()), "owner")
            registered.set()
            await asyncio.Future()

        old = asyncio.create_task(first_turn())
        async def cleanup():
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        await asyncio.wait_for(registered.wait(), 5)
        runner = SimpleNamespace(run_context=SimpleNamespace(context=SimpleNamespace(event=first)),
                                 follow_up=Mock(return_value=None))
        with patch.dict(follow_up._ACTIVE_AGENT_RUNNERS, {latest.unified_msg_origin: runner}):
            self.assertIsNone(follow_up.try_capture_follow_up(latest))
            runner.follow_up.assert_called_once()
            runner.follow_up.reset_mock()
            following = turns.admit(turns.receive(convert(latest), latest, loop.time()), "owner")
            self.assertEqual(tuple(part.native for part in following.items), (first, latest))
            self.assertIsNone(follow_up.try_capture_follow_up(latest))
            runner.follow_up.assert_not_called()
        with self.assertRaises(asyncio.CancelledError):
            await old

    async def test_memory_context_is_ephemeral_and_native_history_survives_restart(self):
        for mode in ("none", "ordinary", "card", "multiple", "read_failure", "write_failure"):
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                fixture = test_memory_gateway.GatewayMemoryTests()
                fixture.setUp()
                bridge = fixture.bridge
                first = "舞萌里最难的谱面是什么"
                answer = "这里讨论舞萌谱面定数。"
                event = fixture.event(first)
                origin = "qq:FriendMessage:fixture"
                event.unified_msg_origin = origin
                event.set_extra("llm_checkpoint_id", "checkpoint-fixture")
                path = str(Path(directory) / "history.sqlite3")
                db = SQLiteDatabase(path)
                await db.initialize()
                try:
                    conv = await db.create_conversation(origin, "qq")
                    request = ProviderRequest(prompt=first, system_prompt="persona",
                                              conversation=SimpleNamespace(cid=conv.conversation_id))
                    async def recall(text, scopes, **options):
                        self.assertTrue(options["automatic"])
                        if text != first or mode in ("none", "write_failure"):
                            return []
                        if mode == "read_failure":
                            raise RuntimeError("fixture backend error")
                        return [Evidence(
                            str(index), f"memory-sentinel-{index}", "source",
                            "content_read" if mode == "card" else "chat",
                            12, True, scopes[0].namespace, 0,
                            card_id="fixture-card" if mode == "card" else None,
                            card_version=1 if mode == "card" else None,
                        ) for index in range(2 if mode == "multiple" else 1)]

                    bridge.runtime.recall = recall
                    await bridge.augment(event, request)
                    self.assertEqual(request.prompt, first)
                    self.assertFalse(request.contexts)
                    runner = ToolLoopAgentRunner()
                    await runner.reset(SimpleNamespace(provider_config={}), request,
                                       SimpleNamespace(), None, None)
                    messages = runner.run_context.messages
                    has_memory = mode in ("ordinary", "card", "multiple")
                    self.assertEqual("memory-sentinel" in messages[0].content, has_memory)
                    tool = ToolCall(id="fixture-tool", function=ToolCall.FunctionBody(name="lookup", arguments="{}"))
                    transient = Message(role="assistant", content="transient-sentinel")
                    transient._no_save = True
                    messages.extend([
                        transient,
                        Message(role="assistant", tool_calls=[tool]),
                        Message(role="tool", content="fixture tool result", tool_call_id=tool.id),
                        Message(role="assistant", content=answer),
                    ])
                    stage = SimpleNamespace(conv_manager=ConversationManager(db))
                    await InternalAgentSubStage._save_to_history(
                        stage, event, request, LLMResponse(role="assistant", completion_text=answer),
                        messages, None,
                    )
                finally:
                    await db.engine.dispose()

                if mode == "none":
                    await asyncio.sleep(12.1)
                db = SQLiteDatabase(path)
                try:
                    restored = await db.get_conversation_by_id(conv.conversation_id)
                    history = restored.content
                    self.assertEqual([item["role"] for item in history],
                                     ["user", "assistant", "tool", "assistant", "_checkpoint"])
                    serialized = json.dumps(history, ensure_ascii=False)
                    self.assertNotIn("memory-sentinel", serialized)
                    self.assertNotIn("transient-sentinel", serialized)
                    self.assertIn("fixture-tool", serialized)
                    self.assertIn("checkpoint-fixture", serialized)
                    followup = "那都有哪些14.9"
                    later = fixture.event(followup)
                    request = ProviderRequest(prompt=followup, system_prompt="persona", contexts=history)
                    await bridge.augment(later, request)
                    await runner.reset(SimpleNamespace(provider_config={}), request,
                                       SimpleNamespace(), None, None)
                    payload = json.dumps([item.model_dump() for item in runner.run_context.messages],
                                         ensure_ascii=False)
                    for expected in (first, answer, followup):
                        self.assertIn(expected, payload)
                    self.assertNotIn("memory-sentinel", payload)
                finally:
                    await db.engine.dispose()
