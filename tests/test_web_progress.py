import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.gateway.reply_schedule import WEB_PROGRESS_TYPE
from fat_fish.integrations import web_chat, web_search


class Chain(SimpleNamespace):
    def message(self, text):
        self.text = text
        return self


class WebProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, {"astrbot.api.event": SimpleNamespace(MessageChain=Chain)}))
        self.sent = []

    def event(self, text, elapsed=5.98, **extras):
        async def send(chain):
            self.sent.append((chain.type, chain.text))

        room = SimpleNamespace(kind=ChatKind.PRIVATE)
        state = dict(_ffa_message_event=SimpleNamespace(text=text, conversation=room),
                     _ffa_platform_admission=SimpleNamespace(role=Role.OWNER),
                     _ffa_latest_arrival=asyncio.get_running_loop().time() - elapsed,
                     _ffa_webresearch=lambda: True, _ffa_platform_authorize=lambda: True,
                     _ffa_daily_natural=True, _ffa_persona_notes=[True, "喵"])
        state.update(extras)
        event = SimpleNamespace(get_extra=state.get, set_extra=state.__setitem__,
                                send=send, is_stopped=lambda: False)
        self.addAsyncCleanup(web_chat.finish_web_progress, event)
        return event

    async def test_classification_and_direct_read_share_ingress_timer(self):
        dynamic = "https://www.bilibili.com/opus/1234"
        previous = (dynamic, (("455", "有趣"),), lambda: True)
        for text, decision, context in (
                ("看看这条动态 " + dynamic, "both", {}),
                ("有趣那条下面还有回复吗", "1", {"_ffa_previous_dynamic_comments": previous}),
                ("看看这条视频 https://www.bilibili.com/video/BV1xx411c7mD", "read", {}),
                ("请概括 https://example.org", "read", {})):
            with self.subTest(text=text):
                self.sent.clear()
                event = self.event(text, **context)

                async def classify(*args, **kwargs):
                    timer = event.get_extra("_ffa_web_progress_task")
                    self.assertIsNotNone(timer)
                    # Less than one second left because reception preceded this hook.
                    await asyncio.wait_for(asyncio.shield(timer), 1)
                    self.assertEqual(self.sent, [(WEB_PROGRESS_TYPE, "喵我还在翻资料，再给我一点点时间")])
                    return decision

                with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", classify):
                    await web_search.prepare_external_scope(None, event)

                async def read(*args, **kwargs):
                    web_chat.start_web_progress(event, "再次请求")
                    return "已读取"

                request = SimpleNamespace(func_tool=None, system_prompt="")
                await web_search.read_requested_page(event, request, SimpleNamespace(call=read))
                self.assertIn("进度提示", request.system_prompt)
                await web_chat.finish_web_progress(event)
                self.assertEqual(len(self.sent), 1)

    async def test_explicit_mutating_command_gets_one_system_wait(self):
        event = self.event("/xhs interact poll", elapsed=6, _ffa_reply_is_command=True,
                           _ffa_mutating_tool_started=True)
        web_chat.start_web_progress(event, activity="xhs", system_message="处理中",
                                    allow_stopped=True)
        await asyncio.wait_for(event.get_extra("_ffa_web_progress_task"), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("【系统】", self.sent[0][1])
        self.assertIn("处理中", self.sent[0][1])

    async def test_prefetch_delivers_before_slow_reader_returns_without_a_model_hint(self):
        event = self.event("看看 https://example.org")
        release = asyncio.Event()
        entered = asyncio.Event()

        async def read(*args, **kwargs):
            entered.set()
            await release.wait()
            return "结果"

        task = asyncio.create_task(web_search.read_requested_page(
            event, SimpleNamespace(func_tool=None, system_prompt=""), SimpleNamespace(call=read)))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(asyncio.shield(event.get_extra("_ffa_web_progress_task")), 1)
            self.assertFalse(task.done())
            self.assertEqual(len(self.sent), 1)
        finally:
            release.set()
            await task

    async def test_scoped_model_voice_is_prepared_without_history_or_request_text(self):
        from unittest.mock import AsyncMock
        from fat_fish.commands.progress import compose, voice_now

        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="我翻得有点慢啦。")))
        context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=provider),
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value=None)),
            persona_manager=SimpleNamespace(resolve_selected_persona=AsyncMock(
                return_value=(None, {"prompt": "扮演一条大肥鱼"}, None, None))))
        for activity in ("web", "search", "explore", "work", "file", "cancel"):
            task = asyncio.create_task(compose(context, "room", "qq", "", activity))
            await task
            self.assertEqual(voice_now(task, "", activity), "我翻得有点慢啦")
            self.assertNotIn("翻得有点慢", voice_now(task, "已切换人格", activity))
            args = provider.text_chat.await_args.kwargs
            self.assertEqual(args["contexts"], [])
            self.assertIsNone(args["func_tool"])
            self.assertIn("扮演一条大肥鱼", args["system_prompt"])
            self.assertNotIn("room", args["prompt"])

    async def test_unfinished_voice_never_delays_timer(self):
        from fat_fish.commands.progress import prepare_voice, voice_now
        task = prepare_voice(lambda: asyncio.sleep(60))
        value = voice_now(task, [False, "喵"], "file")
        self.assertTrue(value.endswith("喵"))
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())

    async def test_developer_wait_pair_survives_system_send_failure_and_checks_revocation(self):
        for case in ("normal", "failed", "revoked"):
            self.sent.clear()
            event = self.event("查一下外部页面", elapsed=7, _ffa_daily_natural=False)
            send = event.send

            async def checked(chain):
                await send(chain)
                if len(self.sent) == 1:
                    if case == "revoked":
                        event.set_extra("_ffa_reply_superseded", True)
                    if case == "failed":
                        raise OSError("send failed")

            event.send = checked
            web_chat.start_web_progress(event, "我去翻一下资料。")
            await event.get_extra("_ffa_web_progress_task")
            self.assertTrue(self.sent[0][1].startswith("【系统】"))
            expected = [] if case == "revoked" else [(WEB_PROGRESS_TYPE, "喵我去翻一下资料")]
            self.assertEqual(self.sent[1:], expected)

    async def test_quick_completion_unrelated_chat_and_revocation_stay_silent(self):
        event = self.event("快速回答", elapsed=0)
        web_chat.start_web_progress(event)
        await web_chat.finish_web_progress(event)
        self.assertTrue(event.get_extra("_ffa_web_progress_task").cancelled())
        event = self.event("把这个当成例子 https://example.org", elapsed=0)
        with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", return_value="chat"):
            await web_search.prepare_external_scope(None, event)
        self.assertTrue(event.get_extra("_ffa_web_progress_task").cancelled())
        for key, value in (("_ffa_reply_superseded", True), ("_ffa_platform_authorize", lambda: False),
                           ("_ffa_webresearch", lambda: False)):
            event = self.event("撤权", elapsed=7, **{key: value})
            web_chat.start_web_progress(event)
            await event.get_extra("_ffa_web_progress_task")
        self.assertEqual(self.sent, [])
