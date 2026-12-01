"""Exercise the locked AstrBot scheduler and WebChat transport against a live repository."""

import asyncio
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish.adapters.astrbot_communication import convert, create_provider
from fat_fish.communication.registry import ProviderContext
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.memory.erasure import LedgerError

try:
    from astrbot.api.message_components import Plain
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
    from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    WebChatAdapter = None


@unittest.skipIf(WebChatAdapter is None, "Requires the patched AstrBot runtime")
class NativeCognitiveHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {"ASTRBOT_DISABLE_METRICS": "1"}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        private = root / "instance" / "private"
        private.mkdir(parents=True)
        self.gateway = PlatformGateway(private=private, cognitive=True)
        self.native = WebChatAdapter({"id": "webchat", "type": "webchat"}, {}, asyncio.Queue())
        self.context = SimpleNamespace()
        self.pipeline = PipelineScheduler(SimpleNamespace(
            plugin_manager=SimpleNamespace(context=self.context)))
        self.enterContext(patch.dict(sys.modules, {
            "astrbot.core.fat_fish_gateway": SimpleNamespace(gateway=self.gateway),
        }))
        event = self.event("setup")
        inbound = convert(event)
        runtime = self.gateway.communication()
        runtime.register(create_provider(inbound.conversation.provider, inbound.conversation.bot,
                                         ProviderContext(lambda: self.native, self.native.send_by_session), {}))
        await runtime.enable(inbound.conversation.provider)
        runtime.identities.confirm_owner_challenge(
            inbound.sender, runtime.identities.issue_owner_challenge(inbound.sender))
        self.assertFalse(hasattr(self.gateway, "memory_bridge"))
        await self.gateway.cognitive_memory.start()
        self.addAsyncCleanup(self.gateway.stop_configured)
        self.addAsyncCleanup(self.gateway.cognitive_memory.stop)
        await asyncio.wait_for(self.gateway.cognitive_memory.gateway._worker.ready.wait(), 5)

    def event(self, message_id, text="合成潮位仪校验已完成"):
        message = AstrBotMessage()
        message.type = MessageType.FRIEND_MESSAGE
        message.message_id = message_id
        message.session_id = "fixture-thread"
        message.timestamp = time.time()
        message.self_id = "fixture-bot"
        message.sender = MessageMember("fixture-user")
        message.message_str = text
        message.message = [Plain(message.message_str)]
        message.raw_message = {}
        return self.native.create_event(message)

    def stored(self):
        with closing(sqlite3.connect(self.gateway.cognitive_memory.database)) as db:
            events = db.execute("SELECT event_kind,phase FROM event ORDER BY id").fetchall()
            jobs = db.execute("SELECT count(*) FROM job WHERE kind='extract'").fetchone()[0]
        return events, jobs

    async def run_pipeline(self, name, *, close_before=None):
        self.assertEqual(self.stored(), ([], 0))
        event = self.event(name)
        queue = webchat_queue_mgr.get_or_create_back_queue(name)
        self.addCleanup(webchat_queue_mgr.remove_back_queue, name)
        owner = self

        class ReplyStage:
            async def process(self, native):
                self.first = await native.send(native.plain_result("第一段"))
                owner.assertEqual(owner.stored(), ([], 0))
                if close_before == "second":
                    webchat_queue_mgr.remove_back_queue(name)
                self.second = await native.send(native.plain_result("第二段"))
                owner.assertEqual(owner.stored(), ([], 0))
                if close_before == "end":
                    webchat_queue_mgr.remove_back_queue(name)

        stage = ReplyStage()
        self.pipeline.stages = [stage]
        await self.pipeline.execute(event)
        frames = []
        while not queue.empty():
            frames.append(queue.get_nowait()["type"])
        state = self.gateway.communication().seen.delivery("ingress", convert(event).event_id)
        return stage, frames, state

    async def test_end_ack_commits_input_receipts_and_job(self):
        stage, frames, state = await self.run_pipeline("native-complete")
        self.assertIs(stage.first, True)
        self.assertIs(stage.second, True)
        self.assertEqual(frames, ["plain", "plain", "end"])
        self.assertEqual(state, "completed")
        self.assertEqual(self.stored(), ([("delivery", "submitted"), ("delivery", "submitted"),
                                         ("delivery", "submitted"), ("inbound", "observed")], 1))

    async def test_refused_segment_keeps_the_turn_out_of_memory(self):
        stage, _, state = await self.run_pipeline("refused-segment", close_before="second")
        self.assertIs(stage.first, True)
        self.assertIs(stage.second, False)
        self.assertEqual(state, "unknown")
        self.assertEqual(self.stored(), ([], 0))

    async def test_refused_end_keeps_the_turn_out_of_memory(self):
        stage, _, state = await self.run_pipeline("refused-end", close_before="end")
        self.assertIs(stage.second, True)
        self.assertEqual(state, "unknown")
        self.assertEqual(self.stored(), ([], 0))

    async def test_refused_stream_completion_keeps_the_turn_out_of_memory(self):
        name = "refused-stream"
        event = self.event(name)
        queue = webchat_queue_mgr.get_or_create_back_queue(name)
        self.addCleanup(webchat_queue_mgr.remove_back_queue, name)
        owner = self

        class ReplyStage:
            async def process(self, native):
                async def generate():
                    yield native.plain_result("流式消息")
                    webchat_queue_mgr.remove_back_queue(name)

                self.response = await native.send_streaming(generate())
                owner.assertEqual(owner.stored(), ([], 0))

        stage = ReplyStage()
        self.pipeline.stages = [stage]
        await self.pipeline.execute(event)
        self.assertIs(stage.response, False)
        self.assertEqual(queue.get_nowait()["type"], "plain")
        self.assertTrue(queue.empty())
        state = self.gateway.communication().seen.delivery("ingress", convert(event).event_id)
        self.assertEqual(state, "unknown")
        self.assertEqual(self.stored(), ([], 0))

    async def test_explicit_notes_and_confirmed_reset_use_only_cognitive_storage(self):
        async def command(name, text):
            native = self.event(name, text)
            queue = webchat_queue_mgr.get_or_create_back_queue(name)
            self.addCleanup(webchat_queue_mgr.remove_back_queue, name)
            await self.pipeline.execute(native)
            return queue.get_nowait()["data"]

        self.assertIn("v1", await command("note-create", "/memory remember tide 潮位表是蓝色"))
        self.assertIn("蓝色", await command("note-key", "/memory search tide"))
        self.assertIn("v2", await command("note-edit", "/memory update tide 1 潮位表是绿色"))
        self.assertIn("绿色", await command("note-new", "/memory search tide"))
        self.assertIn("/confirm", await command("note-reset", "/memory reset"))
        self.assertIn("已清除", await command("note-confirm", "/confirm"))
        self.assertIn("没有匹配", await command("note-erased", "/memory search tide"))
        self.assertFalse(self.gateway.path.with_name("ffa-memory.sqlite3").exists())

    async def test_committed_handoff_reconciles_ingress_without_sending_twice(self):
        name = "committed-before-ingress"
        event = self.event(name)
        queue = webchat_queue_mgr.get_or_create_back_queue(name)
        self.addCleanup(webchat_queue_mgr.remove_back_queue, name)
        runtime = self.gateway.communication()
        owner = self

        class ReplyStage:
            async def process(self, native):
                self.sends += 1
                owner.assertTrue(await native.send(native.plain_result("见已完成回执")))

        stage = ReplyStage()
        stage.sends = 0
        self.pipeline.stages = [stage]
        native_finish = runtime.finish_receive

        def interrupt(message, state):
            if message.message_id == name and state == "completed":
                raise InterruptedError("fixture after cognitive commit")
            return native_finish(message, state)

        with patch.object(runtime, "finish_receive", side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                await self.pipeline.execute(event)
        message = convert(event)
        self.assertEqual(runtime.seen.delivery("ingress", message.event_id), "processing")
        self.assertEqual(self.stored()[1], 1)
        self.assertEqual(queue.get_nowait()["type"], "plain")
        self.assertEqual(queue.get_nowait()["type"], "end")
        await self.pipeline.execute(self.event(name))
        self.assertEqual(runtime.seen.delivery("ingress", message.event_id), "completed")
        self.assertEqual(queue.get_nowait()["type"], "end")
        self.assertEqual(stage.sends, 1)
        self.assertEqual(self.stored()[1], 1)

    async def test_concurrent_frames_keep_distinct_receipts_in_completion_order(self):
        name = "concurrent-native-frames"
        event = self.event(name)
        queue = webchat_queue_mgr.get_or_create_back_queue(name)
        self.addCleanup(webchat_queue_mgr.remove_back_queue, name)
        first_entered, allow_first = asyncio.Event(), asyncio.Event()
        actual_send = event.send

        async def paced(message):
            if message is not None and message.get_plain_text() == "第一段":
                first_entered.set()
                await allow_first.wait()
            return await actual_send(message)

        event.send = paced

        class ReplyStage:
            async def process(self, native):
                async with asyncio.TaskGroup() as group:
                    group.create_task(native.send(native.plain_result("第一段")))
                    await first_entered.wait()
                    try:
                        await native.send(native.plain_result("第二段"))
                    finally:
                        allow_first.set()

        self.pipeline.stages = [ReplyStage()]
        async with asyncio.timeout(10):
            await self.pipeline.execute(event)
        self.assertEqual([queue.get_nowait()["data"] for _ in range(2)], ["第二段", "第一段"])
        self.assertEqual(queue.get_nowait()["type"], "end")
        self.assertEqual(self.stored(), ([("delivery", "submitted")] * 3 + [("inbound", "observed")], 1))

    async def test_copied_controls_cannot_bypass_same_database_writer_lease(self):
        primary = self.gateway.cognitive_memory.controls
        duplicate = primary.with_name("copied-controls")
        await asyncio.to_thread(shutil.copytree, primary, duplicate)
        second = PlatformGateway(private=self.gateway.path.parent, cognitive=True, memory_controls=duplicate)
        with self.assertRaises(LedgerError):
            await second.cognitive_memory.start()

    async def test_second_runtime_cannot_own_live_controls(self):
        second = PlatformGateway(private=self.gateway.path.parent, cognitive=True)
        with self.assertRaises(LedgerError):
            await second.cognitive_memory.start()
        await self.gateway.cognitive_memory.stop()
        await second.cognitive_memory.start()
        await second.cognitive_memory.stop()
