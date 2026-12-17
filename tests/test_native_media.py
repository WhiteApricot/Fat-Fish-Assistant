"""Offline contract tests against the pinned AstrBot media consumers."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import wave
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.adapters.astrbot_communication import convert
from fat_fish.adapters.group_media import GroupMedia
from fat_fish.gateway.media_ingress import prepare_media
from fat_fish.integrations.forwards import ForwardReader
from test_communication import NativeEvent


try:
    from astrbot.api.message_components import File, Image, Node, Plain, Record, Reply, Video
    from astrbot.core import astr_main_agent
    from astrbot.core.pipeline.preprocess_stage import stage as preprocess
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    preprocess = None


class ForwardPluginLoadOrderTest(unittest.IsolatedAsyncioTestCase):
    async def test_collector_late_load_and_unload_control_forward_bridge(self):
        gateway = SimpleNamespace(forward_reader=None)
        event_module = ModuleType("astrbot.api.event")
        event_module.filter = SimpleNamespace(
            on_plugin_loaded=lambda: (lambda handler: handler),
            on_plugin_unloaded=lambda: (lambda handler: handler),
        )
        star_module = ModuleType("astrbot.api.star")
        star_module.Star = object
        gateway_module = ModuleType("astrbot.core.fat_fish_gateway")
        gateway_module.gateway = gateway
        path = Path(__file__).resolve().parents[1] / "src/fat_fish/integrations/core/forwards.py"
        spec = importlib.util.spec_from_file_location("fixture_forward_plugin", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            event_module.__name__: event_module,
            star_module.__name__: star_module,
            gateway_module.__name__: gateway_module,
        }):
            spec.loader.exec_module(module)
            plugin = module.FatFishForwards()
            plugin.context = SimpleNamespace(get_registered_star=lambda name: None)
            await plugin.initialize()
            self.assertIsNone(gateway.forward_reader)
            collector = SimpleNamespace(_is_private_message_event=lambda event: True)
            updated = SimpleNamespace(name=plugin.collector_name, activated=True,
                                      version="2.9.3", star_cls=collector)
            await plugin.collector_loaded(updated)
            self.assertIs(gateway.forward_reader, plugin.reader)
            self.assertFalse(collector._is_private_message_event(
                SimpleNamespace(get_extra=lambda key: True)))
            await plugin.collector_unloaded(updated)
            self.assertIsNone(gateway.forward_reader)
            self.assertTrue(collector._is_private_message_event(None))
            await plugin.terminate()


@unittest.skipUnless(preprocess is not None, "Requires pinned AstrBot test runtime")
class NativeMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_or_unattributed_quote_is_rejected_before_preprocessing(self):
        for author in ("42", 0):
            event = NativeEvent(parts=[Reply(id="quote", sender_id=author, chain=[Plain("私密资料")])])
            with self.assertRaises(PermissionError):
                await prepare_media(event, lambda: True, author_allowed=lambda account: account != "42")

    async def test_qq_quote_checks_populated_native_reply_against_the_current_peer(self):
        from fat_fish.adapters.qq_quote import resolve_quote_thread

        reply = Reply(id="-42", sender_id="32", chain=[Plain("unverified native content")])
        raw = {"message_id": -42, "message_type": "private", "sender": {"user_id": 32},
               "message": [{"type": "text", "data": {"text": "verified content"}}]}
        event = NativeEvent(platform="aiocqhttp", parts=[reply])
        event.bot.call_action = AsyncMock(side_effect=[raw, {"messages": []}])
        live = True
        quote, _ = await resolve_quote_thread(event, reply, author_allowed=lambda user: user == "32",
                                              message_allowed=lambda *_: live)
        ident, valid = event.get_extra("_ffa_verified_text_quote")
        self.assertEqual(ident, "-42")
        self.assertTrue(valid())
        live = False
        self.assertFalse(valid())
        self.assertIn("verified content", quote)
        self.assertNotIn("unverified native content", quote)
        self.assertEqual(event.bot.call_action.await_args_list[0].kwargs, {"message_id": -42})

        for response in (dict(raw, sender={"user_id": 33}), dict(raw, message_id=42), None):
            with self.subTest(response=response):
                event.bot.call_action = AsyncMock(return_value=response)
                self.assertEqual(await resolve_quote_thread(event, reply), ("", []))
                event.bot.call_action.assert_awaited_once_with("get_msg", message_id=-42)

    async def test_qq_miniapp_shortlink_is_normalized_before_chat_merge(self):
        from astrbot.api.message_components import Json
        from fat_fish.integrations.qq_bili_card import card_link

        def raw(url):
            payload = {"meta": {"detail_1": {"url": "https://example.test/mini", "qqdocurl": url}}}
            return {"message": [{"type": "json", "data": {"data": json.dumps(payload)}}]}

        for invalid in ("https://bili2233.cn.evil.test/Ab123", "https://bili2233.cn@evil.test/Ab123",
                        "http://bili2233.cn/Ab123", "https://bili2233.cn/Ab123/extra"):
            self.assertIsNone(card_link(raw(invalid)))
        link = "https://bili2233.cn/Ab123"
        envelope = raw(link + "?share_source=qq&tracking=unused")
        native = Json(data=envelope["message"][0]["data"]["data"])
        card = NativeEvent(platform="aiocqhttp", text="[QQ小程序]", parts=[native], raw=envelope)
        message = convert(card)
        self.assertEqual(card.get_extra("_ffa_qq_bili_card_link"), link)
        self.assertIsInstance(card.parts[0], Plain)
        self.assertNotIn("tracking", message.text)
        card.parts.append(Plain("说说这段视频"))
        await prepare_media(card, lambda: True)
        self.assertEqual([item.text for item in card.parts], [link, "说说这段视频"])

    async def test_qq_quote_reuses_only_authorized_original_bili_card(self):
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        card = {"type": "json", "data": {"data": {"meta": {"detail": {
            "source": "哔哩哔哩", "pagePath": "/video?bvid=BV11TCgz8EFb",
        }}}}}
        text_only = {"type": "text", "data": {"text": "[QQ小程序] https://www.bilibili.com/video/BV19RkDzdERE"}}
        original = NativeEvent(platform="aiocqhttp", ident="41", text="[QQ小程序]",
                               raw={"message": [card]})
        original_message = convert(original)
        provider = OneBotCommunication(original_message.conversation.provider, original_message.conversation.bot, None)
        provider.retractions = SimpleNamespace(is_recalled=Mock(return_value=False), track=Mock(return_value=True))
        cases = {
            "native": ([card], 32, "42", "", "重新看一下这个视频", True),
            "display_only": ([text_only], 32, "41", "", "重新看一下这个视频", True),
            "missing_verified_card": ([text_only], 32, "42", "", "重新看一下这个视频", False),
            "different_sender": ([card], 33, "42", "", "重新看一下这个视频", False),
            "group_quote": ([card], 32, "42", "99", "重新看一下这个视频", False),
            "normal_chat": ([card], 32, "42", "", "谢谢", False),
            "new_search": ([card], 32, "42", "", "搜一下其他视频", False),
        }
        self.assertTrue(provider.track_inbound(original, original_message))

        for name, (chain, author, quoted_id, group, text, expected) in cases.items():
            with self.subTest(name=name):
                event = NativeEvent(platform="aiocqhttp", group=group, ident="50", text=text,
                                    parts=[Reply(id=quoted_id, sender_id="32")])
                message = convert(event)
                event.set_extra("_ffa_message_event", message)
                event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
                raw_quote = {"message_id": quoted_id, "sender": {"user_id": author}, "message": chain,
                             "message_type": "group" if group else "private", "group_id": group}
                event.bot.call_action = AsyncMock(side_effect=[raw_quote, {"messages": []}])
                if author != 32:
                    with self.assertRaises(PermissionError):
                        await provider.prepare_media(event, message, lambda: True, lambda _: True)
                    self.assertIsNone(event.get_extra("_ffa_verified_qq_quote_card"))
                    continue
                await provider.prepare_media(event, message, lambda: True, lambda user: user == "32")
                event.set_extra("_ffa_bili_video_intent", ("read" if expected else "chat", frozenset(), False))
                evidence = json.dumps({"status": "partial", "source": {"url": url}, "text": "字幕样本"},
                                      ensure_ascii=False)
                request = SimpleNamespace(func_tool=None, system_prompt="")
                with patch.object(web_search.bilibili_read, "read", AsyncMock(return_value=evidence)) as read:
                    tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
                    self.assertEqual(tool is not None, expected)
                    await web_search.read_requested_page(event, request, tool)
                    if expected:
                        self.assertEqual(read.await_args.args[0].url, url)
                        self.assertIn("字幕样本", request.system_prompt)
                    else:
                        read.assert_not_awaited()

    async def test_exploration_and_chat_share_fields_but_keep_their_budgets(self):
        from dataclasses import asdict
        from fat_fish.integrations import bili_chat_video

        reference = bili_chat_video.bilibili_read.resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        part = {"number": 1, "cid": "25", "duration_seconds": 16}
        public = {"source": asdict(reference), "authentication": "anonymous", "status": "partial",
                  "metadata": {"aid": "80", "parts": [part]}}
        load = AsyncMock(return_value=json.dumps(public))
        comments = AsyncMock(return_value={"status": "sampled", "items": [{"text": "第一条评论"}]})
        danmaku = Mock(return_value={"status": "sampled", "items": [{"time_seconds": 2, "text": "弹幕"}]})
        with patch.object(bili_chat_video.bilibili_read, "read_target", load), patch.object(
                bili_chat_video.bilibili_read, "read_public_comments", comments), patch.object(
                bili_chat_video, "_tool", return_value=Path("bili.mjs")), patch.object(
                bili_chat_video, "_public_media", danmaku):
            fields = {"comments", "danmaku"}
            result = json.loads(await bili_chat_video.focused_video_read(
                reference.url, fields, 1, account_reads=False, allowed=lambda: True,
            ))
            explored = json.loads(await bili_chat_video.focused_video_read(
                reference.url, fields, 1, account_reads=False, authorize=AsyncMock(return_value=True),
                preloaded=public, expanded=True,
            ))
        load.assert_awaited_once_with(reference.url, public_only=True)
        self.assertEqual(result["comments"], explored["comments"])
        self.assertEqual(result["danmaku"], explored["danmaku"])
        self.assertEqual([call.kwargs["expanded"] for call in comments.await_args_list], [False, True])
        self.assertEqual([call.kwargs["expanded"] for call in danmaku.call_args_list], [False, True])
        self.assertNotIn("comments", public)
        self.assertNotIn("danmaku", public)

    async def test_shared_subtitle_read_does_not_repeat_public_or_bypass_cooldown(self):
        from dataclasses import asdict
        from fat_fish.integrations import bili_chat_video

        reference = bili_chat_video.bilibili_read.resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        part = {"number": 1, "cid": "25", "duration_seconds": 16}
        public = {"source": asdict(reference), "authentication": "anonymous", "status": "partial",
                  "metadata": {"aid": "80", "parts": [part]}}
        authorize = AsyncMock(return_value=True)
        anonymous_subtitles = AsyncMock(return_value={"subtitle_read": "cooldown"})
        account_subtitles = AsyncMock(return_value={"source": asdict(reference), "status": "partial", "part": 1,
                                                   "cid": "25", "subtitles": {"sample_lines": 1}})
        comments = AsyncMock()
        with patch.object(bili_chat_video.bilibili_read, "read_public_video_subtitle_part", anonymous_subtitles), \
                patch.object(bili_chat_video.bilibili_read, "read_target_subtitles", account_subtitles), \
                patch.object(bili_chat_video, "_read_video_comments", comments):
            result = json.loads(await bili_chat_video.focused_video_read(
                reference.url, {"subtitles", "comments"}, 1, account_reads=True,
                authorize=authorize, preloaded=public, expanded=True,
            ))
            self.assertIs(result["read_throttled"], True)
            self.assertEqual(result["subtitles"]["status"], "blocked")
            account_subtitles.assert_not_awaited()
            comments.assert_not_awaited()
            sampled = await bili_chat_video.read_video_subtitle_part(
                reference, part, authorize=authorize, account_reads=True, public_attempt={"subtitle_read": "incomplete"},
            )
            self.assertEqual(sampled["authentication"], "verified_bot")
            self.assertEqual(sampled["subtitle_read"], "sampled")
            self.assertEqual(sampled["subtitles"]["sample_lines"], 1)
        anonymous_subtitles.assert_awaited_once()
        account_subtitles.assert_awaited_once_with(reference.url, part=1, cid="25", language="auto")

    async def test_shared_overview_reuses_public_source_and_rejects_uncorrelated_snapshot(self):
        from dataclasses import asdict
        from fat_fish.integrations import bili_chat_video

        reference = bili_chat_video.bilibili_read.resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        public = {"source": asdict(reference), "authentication": "anonymous", "status": "partial"}
        private = {**public, "authentication": "verified_bot"}
        load = AsyncMock(return_value=json.dumps(private))
        with patch.object(bili_chat_video.bilibili_read, "read_target", load):
            chosen, anonymous = await bili_chat_video.video_overview(
                reference.url, account_reads=True, allowed=lambda: True, public=public,
            )
            self.assertEqual(chosen, private)
            self.assertEqual(anonymous, public)
            bad_source = {**public, "source": {**public["source"], "native_id": "BV1QUW46oEHM"}}
            with self.assertRaises(ValueError):
                await bili_chat_video.video_overview(reference.url, account_reads=True,
                                                     authorize=AsyncMock(return_value=True), public=bad_source)
            limited, _ = await bili_chat_video.video_overview(
                reference.url, account_reads=True, allowed=lambda: True, public={**public, "subtitle_read": "cooldown"},
            )
            self.assertIs(limited["read_throttled"], True)
        load.assert_awaited_once_with(reference.url)

    async def test_bili_read_mechanics_are_hidden_in_native_prefetch_and_retry(self):
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        coverage = "本次取证报告仅覆盖首P字幕的起点样本，未验证画面和原声。"
        evidence = {"status": "partial", "source": {"kind": "video", "url": url}, "coverage": coverage,
                    "subtitle_read": "incomplete", "subtitles": {
                        "sample_lines": 1, "coverage_end_seconds": 4, "covered_seconds": 2, "gap_count": 1,
                        "coverage_intervals_seconds": [[0, 1], [3, 4]], "sample": [{"text": "还剩一千条任务。"}],
                    }}
        supported = frozenset({"subtitles"})
        for mode in ("native", "prefetch", "retry", "diagnostics", "failure"):
            with self.subTest(mode=mode):
                retry = mode == "retry"
                text = "能再试一次吗？" if retry else "读一下这个视频，讲讲结尾 " + url
                event = NativeEvent(platform="aiocqhttp", text=text)
                event.set_extra("_ffa_message_event", convert(event))
                event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
                details = frozenset({"diagnostics", "counts"}) if mode == "diagnostics" else frozenset()
                event.set_extra("_ffa_bili_video_intent", ("retry" if retry else "content", supported, False, 1, details))
                if retry:
                    event.set_extra("_ffa_qq_previous_card_read", (url, lambda: True))
                    event.set_extra("_ffa_qq_previous_read_retry_scope", (True, supported, 1, False))
                request = SimpleNamespace(func_tool=None, system_prompt="")
                payload = evidence if mode != "failure" else {
                    "status": "unavailable", "source": evidence["source"], "reason": "请在 DeepSeek Harness 登录 B 站。",
                }
                focused = AsyncMock(return_value=json.dumps(payload, ensure_ascii=False))
                with patch("fat_fish.integrations.bili_chat_video.focused_video_read", focused):
                    tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
                    self.assertIsNotNone(tool)
                    self.assertNotIn("B 站回答提示", request.system_prompt)
                    if mode == "native":
                        result = await tool.call(SimpleNamespace(context=SimpleNamespace(event=event)), query=text)
                    else:
                        await web_search.read_requested_page(event, request, tool)
                        result = request.system_prompt
                focused.assert_awaited_once()
                self.assertEqual(result.count("B 站回答提示"), 1)
                self.assertIn("已有足够资料就直接说内容", result)
                self.assertIn("缺少回答问题所必需的资料", result)
                if mode == "failure":
                    self.assertIn(payload["reason"], result)
                    self.assertEqual(event.get_extra("_ffa_bili_read_feedback"), payload["reason"])
                else:
                    self.assertIn("还剩一千条任务", result)
                    self.assertEqual(coverage in result, mode == "diagnostics")
                    for field in ("coverage_end_seconds", "coverage_intervals_seconds", "covered_seconds", "gap_count"):
                        self.assertEqual(field in result, mode == "diagnostics")
                    self.assertEqual("sample_lines" in result, mode == "diagnostics")
                    self.assertNotIn("只按实际资料描述覆盖范围", result)

    async def test_ordinary_chat_with_past_bili_receipt_has_no_reading_reminder(self):
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        event = NativeEvent(platform="aiocqhttp", text="晚上好，今天过得怎么样？")
        event.set_extra("_ffa_message_event", convert(event))
        event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
        event.set_extra("_ffa_qq_previous_card_read", (url, lambda: True))
        event.set_extra("_ffa_bili_video_intent", ("chat", frozenset(), False))
        event.set_extra("_ffa_command_intent_receipts", ({"result": "之前 B 站读取已完成"},))
        request = SimpleNamespace(func_tool=None, system_prompt="普通聊天")
        with patch("fat_fish.integrations.bili_chat_video.focused_video_read", AsyncMock()) as focused:
            tool = web_search.offer_search(event, request, {}, resolved_key="fixture", may_search=lambda: True)
            self.assertIsNone(tool)
            await web_search.read_requested_page(event, request, tool)
            focused.assert_not_awaited()
        self.assertNotIn("B 站回答提示", request.system_prompt)
        self.assertNotIn("已有足够资料就直接说内容", request.system_prompt)
        self.assertNotIn("本轮 B 站读取", request.system_prompt)

    async def test_qq_recent_video_evidence_uses_current_verified_source_only(self):
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search
        from fat_fish.integrations.qq_bili_card import RecentCardReads

        old_url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        new_url = "https://www.bilibili.com/video/BV1QUW46oEHM"
        base = convert(NativeEvent(platform="aiocqhttp", text=new_url))
        scope = ("owner", base.sender.storage_key, base.conversation.storage_key)
        now = 0
        recent = RecentCardReads(clock=lambda: now)
        recent.remember(scope, recent.begin(scope)[0], old_url, [base])
        allowed = True
        recent.remember(scope, recent.begin(scope)[0], new_url, [base], source_allowed=lambda: allowed)
        _, latest = recent.begin(scope)
        anchor = (latest.url, lambda: recent.current(latest))

        async def evidence(target, fields, part, **_):
            self.assertEqual(fields, {"comments"})
            return json.dumps({"status": "partial", "source": {"url": target},
                               "comments": {"status": "sampled", "items": [{"text": "实际热评"}]}},
                              ensure_ascii=False)

        cases = (
            ("我是说，评论区最好笑的", "", None, anchor, new_url),
            ("再看一下，评论区最搞笑的是什么", "", None, anchor, new_url),
            ("我想问评论区最好笑的", "", None, anchor, new_url),
            ("再看看呢，评论区都在讨论什么", "", None, anchor, new_url),
            ("那再瞧瞧吧，评论区说了什么", "", None, anchor, new_url),
            (old_url + " 评论区最好笑的", "", None, anchor, old_url),
            (old_url + "\n我说的事这个视频的评论区", "", None, anchor, old_url),
            (old_url + " 这回想问的是这条视频的热评", "", None, anchor, old_url),
            ("再看一下，评论区最搞笑的是什么", "", None, None, None),
            ("再看看呢，评论区都在讨论什么", "", None, None, None),
            ("我是说，评论区最好笑的", "", Reply(id="99", sender_id="32"), anchor, None),
            ("我是说，评论区最好笑的", "78", None, anchor, None),
            ("我很喜欢这个视频的评论区", "", None, anchor, None),
            ("另一部视频评论区最好笑的是什么", "", None, anchor, None),
        )
        for index, (text, group, quote, previous, expected) in enumerate(cases):
            with self.subTest(text=text, group=group, quote=quote):
                event = NativeEvent(platform="aiocqhttp", group=group, ident=str(index + 100), text=text,
                                    parts=[quote] if quote else ())
                event.set_extra("_ffa_message_event", convert(event))
                event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
                event.set_extra("_ffa_qq_previous_card_read", previous)
                request = SimpleNamespace(func_tool=None, system_prompt="")
                needs_source = not group and text.startswith(("我是说", "再看一下", "再看看呢"))
                if expected or needs_source:
                    event.set_extra("_ffa_bili_video_intent", ("evidence", frozenset({"comments"}), False))
                self.assertEqual(web_search.scoped_bili_comment_question(event, text), bool(expected or needs_source))
                focused = AsyncMock(side_effect=evidence)
                with patch("fat_fish.integrations.bili_chat_video.focused_video_read", focused):
                    tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
                    await web_search.read_requested_page(event, request, tool)
                if expected:
                    focused.assert_awaited_once()
                    self.assertEqual(focused.await_args.args[0], expected)
                    self.assertEqual(event.get_extra("_ffa_qq_card_read_receipt"),
                                     (expected, not text.startswith("https://"), None))
                    self.assertIn("实际热评", request.system_prompt)
                else:
                    focused.assert_not_awaited()
                    if needs_source:
                        self.assertIn("提供链接或引用", request.system_prompt)

        event = NativeEvent(platform="aiocqhttp", ident="200", text="我是说，评论区最好笑的")
        event.set_extra("_ffa_message_event", convert(event))
        event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
        event.set_extra("_ffa_qq_previous_card_read", anchor)
        event.set_extra("_ffa_bili_video_intent", ("evidence", frozenset({"comments"}), False))
        request = SimpleNamespace(func_tool=None, system_prompt="")
        tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
        self.assertIsNotNone(tool)
        allowed = False
        with patch("fat_fish.integrations.bili_chat_video.focused_video_read", AsyncMock()) as focused:
            await web_search.read_requested_page(event, request, tool)
        focused.assert_not_awaited()
        self.assertIn("权限已变化", request.system_prompt)

    async def test_chat_media_enqueues_only_verified_video_and_never_implies_upload(self):
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        cases = (
            (f"看一下视频画面 {url}", None, "local-frames", ("evidence", {"frames"}, False)),
            (f"请转写原声 {url}", None, "local-audio", ("evidence", {"audio"}, False)),
            (f"只取开头的原声，别截画面 {url}", None, "local-audio", ("evidence", {"audio"}, False)),
            (f"本地抽帧并取一点原声 {url}", None, "local-media", ("evidence", {"frames", "audio"}, False)),
            (f"帮我精读这个视频 {url}", None, "local-media", ("content", set(), True)),
            (f"看一下视频画面 {url}。允许把这条公开视频画面样本发送给外部视觉模型", None, "frames",
             ("evidence", {"frames"}, False)),
            (f"请转写原声 {url}。允许发送开头音频样本给外部语音转写", None, "transcribe",
             ("evidence", {"audio"}, False)),
            (f"看一下视频画面 {url}。不要上传。允许发送画面样本给外部视觉模型", None, "local-frames",
             ("evidence", {"frames"}, False)),
            ("刚才这个视频的画面内容", (url, lambda: True), "local-frames", ("evidence", {"frames"}, False)),
            ("刚才那条只留原声样本", (url, lambda: True), "local-audio", ("evidence", {"audio"}, False)),
            ("我想看看这个视频的画面内容", None, None, None),
        )
        evidence = json.dumps({"status": "partial", "source": {"kind": "video", "url": url},
                               "authentication": "anonymous", "metadata": {"duration_seconds": 16,
                               "parts": [{"number": 1, "cid": "25"}]}})
        for index, (message, previous, expected, selection) in enumerate(cases):
            with self.subTest(message=message):
                event = NativeEvent(platform="aiocqhttp", ident=str(index + 200), text=message)
                event.set_extra("_ffa_message_event", convert(event))
                event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
                event.set_extra("_ffa_qq_previous_card_read", previous)
                event.set_extra("_ffa_bili_video_intent", selection)
                queue = AsyncMock(return_value="已安排，完成后在这里回报。")
                event.set_extra("_ffa_enqueue_bili_chat_media", queue)
                request = SimpleNamespace(func_tool=None, system_prompt="")
                with patch("fat_fish.integrations.bili_chat_video.focused_video_read",
                           AsyncMock(return_value=evidence)):
                    tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
                    await web_search.read_requested_page(event, request, tool)
                    await web_search.read_requested_page(event, request, tool)
                if expected:
                    queue.assert_awaited_once()
                    document, mode, authorized = queue.await_args.args
                    self.assertEqual(document["source"]["url"], url)
                    self.assertEqual(mode, expected)
                    self.assertTrue(authorized())
                    self.assertIn("已安排，完成后在这里回报", request.system_prompt)
                else:
                    queue.assert_not_awaited()

    async def test_qq_quote_read_cancels_after_source_recall(self):
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.core.identity import Role
        from fat_fish.integrations import web_search

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        event = NativeEvent(platform="aiocqhttp", ident="50", text="重新看一下这个视频",
                            parts=[Reply(id="41", sender_id="32")])
        message = convert(event)
        event.set_extra("_ffa_message_event", message)
        event.set_extra("_ffa_platform_admission", SimpleNamespace(principal_id="owner", role=Role.OWNER))
        provider = OneBotCommunication(message.conversation.provider, message.conversation.bot, None)
        provider.retractions = SimpleNamespace(is_recalled=Mock(return_value=False))
        event.bot.call_action = AsyncMock(side_effect=[
            {"message_id": 41, "message_type": "private", "sender": {"user_id": 32},
             "message": [{"type": "share", "data": {"url": url}}]},
            {"messages": []},
        ])
        await provider.prepare_media(event, message, lambda: True, lambda author: author == "32")
        event.set_extra("_ffa_bili_video_intent", ("read", frozenset(), False))
        request = SimpleNamespace(func_tool=None, system_prompt="")
        tool = web_search.offer_search(event, request, {}, resolved_key="", may_search=lambda: True)
        self.assertIsNotNone(tool)
        provider.retractions.is_recalled.return_value = True
        with patch.object(web_search.bilibili_read, "read", AsyncMock()) as read:
            await web_search.read_requested_page(event, request, tool)
            read.assert_not_awaited()
        self.assertIn("权限已变化", request.system_prompt)
        provider.retractions.is_recalled.assert_called_with(message.conversation, "32", "41")

    async def test_qq_direct_quote_fingerprint_requires_bot_and_current_authenticated_peer(self):
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.gateway.quote_context import quote_text_digest

        event = NativeEvent(platform="aiocqhttp", sender="32", parts=[Reply(id="-42", sender_id="900")])
        message = convert(event)
        provider = OneBotCommunication(message.conversation.provider, message.conversation.bot, None)
        raw = {"message_id": -42, "message_type": "private", "target_id": 32,
               "sender": {"user_id": 900}, "message": [{"type": "text", "data": {"text": "【系统】结果\r\n一条"}}]}
        event.bot.call_action = AsyncMock(return_value=raw)
        self.assertEqual(await provider.verify_private_bot_quote(event, message),
                         ("-42", quote_text_digest("【系统】结果\n一条")))
        event.bot.call_action.assert_awaited_once_with("get_msg", message_id=-42)
        event.bot.call_action = AsyncMock(return_value=dict(raw, sender={"user_id": 32}))
        self.assertIsNone(await provider.verify_private_bot_quote(event, message))
        event.bot.call_action = AsyncMock(side_effect=[dict(raw, target_id=99), {"messages": []}])
        self.assertIsNone(await provider.verify_private_bot_quote(event, message))

    async def test_file_quote_requires_a_native_private_bot_file(self):
        from fat_fish.adapters.onebot_communication import OneBotCommunication

        event = NativeEvent(platform="aiocqhttp", sender="32", parts=[Reply(id="-42", sender_id="900")])
        message = convert(event)
        provider = OneBotCommunication(message.conversation.provider, message.conversation.bot, None)
        raw = {"message_id": -42, "message_type": "private", "target_id": 32,
               "sender": {"user_id": 900}, "message": [{"type": "file", "data": {"name": "demo.txt"}}]}
        event.bot.call_action = AsyncMock(return_value=raw)
        self.assertTrue(await provider.verify_private_file_quote(event, message))
        event.bot.call_action.assert_awaited_once_with("get_msg", message_id=-42)
        for override in (dict(message_id=42), dict(sender={"user_id": 32}), dict(target_id=99),
                         dict(message=[{"type": "text", "data": {"text": "demo.txt"}}])):
            event.bot.call_action = AsyncMock(side_effect=[dict(raw, **override), {"messages": []}])
            self.assertFalse(await provider.verify_private_file_quote(event, message))

    async def test_sent_file_is_in_the_serialized_followup(self):
        from astrbot.core.provider.entities import ProviderRequest
        from plugins.fat_fish_core.main import FatFishGuard
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.communication.model import Media
        from fat_fish.work.context import WorkFileReply
        from collections import OrderedDict

        gateway = PlatformGateway.__new__(PlatformGateway)
        gateway._command_receipts = OrderedDict()
        event = NativeEvent(platform="aiocqhttp")
        room = convert(event).conversation
        key = "owner", room.storage_key
        gateway._record_program_receipt("owner", room, "正在检索")
        gateway._record_program_receipt("owner", room, WorkFileReply(
            "已完成", (Media("file", filename="人物关系.docx"),), excerpt="本篇选自《水浒传》。"))
        req = ProviderRequest(prompt="这是什么书？")
        event.set_extra("_ffa_timed_program_receipts", gateway._followup_receipts(key, req.prompt, timed=True))
        for _ in range(2):
            await FatFishGuard.apply_personal_preference(None, event, req)
        message = json.dumps(await req.assemble_context(), ensure_ascii=False)
        self.assertEqual(message.count("水浒传"), 1)
        self.assertIn("人物关系.docx", message)
        self.assertNotIn("水浒传", req.system_prompt)
        self.assertIn("已完成", req.system_prompt)

    async def test_qq_private_quote_of_one_image_does_not_imply_two_images(self):
        from fat_fish.adapters.qq_quote import resolve_quote_thread
        from plugins.fat_fish_core.main import FatFishGuard

        reply = Reply(id="42")
        event = NativeEvent(platform="aiocqhttp", parts=[reply])
        quoted_image = "https://gchat.qpic.cn/quoted"
        other_image = "https://gchat.qpic.cn/other"

        def row(message_id, timestamp, url):
            return {"message_id": message_id, "message_type": "private", "time": timestamp,
                    "sender": {"user_id": 32}, "message": [{"type": "image", "data": {"url": url}}]}

        direct = row(42, 20, quoted_image)
        neighbor = row(41, 10, other_image)
        event.bot.call_action = AsyncMock(side_effect=[direct, {"messages": [neighbor, direct]}])
        quote, images = await resolve_quote_thread(event, reply, author_allowed=lambda user: user == "32")
        self.assertEqual(images, [quoted_image])
        self.assertEqual(event.get_extra("_ffa_qq_quote_image_counts"), (1, 0))
        event.set_extra("_ffa_quoted_context", quote)

        for attached in ([], [quoted_image]):
            with self.subTest(attached=len(attached)):
                request = SimpleNamespace(prompt="这两张图是什么？", system_prompt="", image_urls=attached)
                await FatFishGuard.apply_personal_preference(None, event, request)
                self.assertIn("直接引用含 1 张图", request.system_prompt)
                self.assertIn(f"本轮预处理合计准备了 {len(attached)} 张图", request.system_prompt)
                self.assertIn("附近聊天文字与用户说的图片数量不能证明另有图片", request.system_prompt)
                self.assertEqual(request.image_urls, attached)

    async def test_qq_quote_only_uses_matching_group_history(self):
        from fat_fish.adapters.qq_quote import resolve_quote_thread

        reply = Reply(id="-42")
        event = NativeEvent(platform="aiocqhttp", group="10", parts=[reply])

        def row(message_id, group, time, text):
            return {"message_id": message_id, "message_type": "group", "group_id": group, "time": time,
                    "sender": {"user_id": 32}, "message": [{"type": "text", "data": {"text": text}}]}

        quoted = row(-42, 10, 20, "target")
        history = {"messages": [row(18, 10, 30, "later"), row(-9, 11, 18, "foreign"),
                                quoted, row(99, 10, 10, "earlier")]}
        event.bot.call_action = AsyncMock(side_effect=[quoted, history])
        quote, _ = await resolve_quote_thread(event, reply, author_allowed=lambda user: user == "32")
        self.assertIn("<before_quote>", quote)
        self.assertIn("earlier", quote)
        self.assertIn("<after_quote>", quote)
        self.assertIn("later", quote)
        self.assertNotIn("foreign", quote)

        event.bot.call_action = AsyncMock(side_effect=[quoted, history])
        quote, _ = await resolve_quote_thread(event, reply, message_allowed=lambda ident, _: ident != "18")
        self.assertNotIn("later", quote)
        event.bot.call_action = AsyncMock(return_value=quoted)
        self.assertEqual(await resolve_quote_thread(event, reply, message_allowed=lambda *_: False), ("", []))

        event.bot.call_action = AsyncMock(return_value=dict(quoted, group_id=11))
        self.assertEqual(await resolve_quote_thread(event, reply), ("", []))

    async def test_merged_private_qq_retains_text_only_with_all_recall_links(self):
        from astrbot.core.agent.message import ImageURLPart, Message, TextPart
        from fat_fish.adapters.onebot_retraction import OneBotRetractions
        from fat_fish.communication.model import MessageRetraction
        from plugins.fat_fish_core.main import FatFishGuard
        from test_communication import QQ

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = OneBotRetractions(QQ, "900", SimpleNamespace(private_dir=root))
        sources = [convert(NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", ident=ident))
                   for ident in ("-42", "-43")]
        room = sources[0].conversation
        previous = Message(role="assistant", content="Previous")
        user = Message(role="user", content=[
            TextPart(text="Please describe the images"),
            ImageURLPart(image_url={"url": "https://example.test/image"}),
        ])
        answer = Message(role="assistant", content="The images compare two models.")
        ledger.track(sources[0])

        async def save_merged(extra=None, track=True):
            event = NativeEvent()
            event.set_extra("_ffa_original_input", sources[-1])
            event.set_extra("_ffa_platform_admission", object())
            event.set_extra("_ffa_filter_recalled_history",
                            lambda messages: ledger.filter_history(room, sources, messages))
            if track:
                event.set_extra("_ffa_track_merged_history",
                                lambda message: ledger.tracks_history(room, sources, message))
            if extra:
                event.set_extra(extra, True)
            context = SimpleNamespace(messages=[previous, user])
            await FatFishGuard.track_chat_request(None, event, context)
            context.messages.append(answer)
            response = SimpleNamespace(completion_text=answer.content, result_chain=None)
            await FatFishGuard.track_usage(None, event, context, response)
            return context.messages

        self.assertEqual(await save_merged(), [previous])
        ledger.track(sources[1])
        self.assertEqual(await save_merged(track=False), [previous])
        for extra in ("_ffa_reply_superseded", "_ffa_persona_denied", "_ffa_memory_regenerated"):
            self.assertEqual(await save_merged(extra), [previous])
        retained = await save_merged()
        self.assertEqual(retained, [previous, Message(role="user", content="Please describe the images"), answer])
        ledger._mark(MessageRetraction(room, sources[0].sender, sources[0].message_id))
        next_user = Message(role="user", content="Next question")
        self.assertEqual(ledger.filter_history(room, (), [*retained, next_user]), [previous, next_user])
        self.assertEqual(await save_merged(), [previous])

    async def test_denied_persona_is_removed_from_native_agent_history(self):
        from astrbot.core.agent.message import Message
        from plugins.fat_fish_core.main import FatFishGuard

        event = NativeEvent()
        event.set_extra("_ffa_platform_admission", object())
        event.set_extra("_ffa_management_turn", object())
        previous = Message(role="assistant", content="Earlier conversation")
        injected = Message(role="user", content="Modify persona without permission")
        context = SimpleNamespace(messages=[previous, injected])
        await FatFishGuard.track_chat_request(None, event, context)
        event.set_extra("_ffa_persona_denied", True)
        context.messages.append(Message(role="assistant", content="I changed the persona"))
        response = SimpleNamespace(completion_text="I changed the persona", result_chain=object())
        await FatFishGuard.track_usage(None, event, context, response)
        self.assertEqual(context.messages, [previous])
        self.assertEqual(response.completion_text, "")
        self.assertIsNone(response.result_chain)

    async def test_html_fallback_uses_text_without_upload_and_rejects_binary(self):
        from fat_fish.integrations.text_files import upload_attachments
        from fat_fish.gateway.media_ingress import UnsupportedMedia

        for platform in ("aiocqhttp", "lark"):
            attachment = File(name="sample.html", url="https://example.qq.com/sample")
            event = NativeEvent(platform=platform)
            event.set_extra("_ffa_document_parts", (attachment,))
            with patch("fat_fish.integrations.text_files.fetch_bytes",
                       new=AsyncMock(return_value=b"<p>Complete attachment text.</p>")), patch(
                "fat_fish.integrations.text_files.chat_provider", new=AsyncMock()
            ) as provider:
                await upload_attachments(event, None, lambda: True)
                provider.assert_not_called()
                self.assertEqual(event.get_extra("_ffa_document_texts"), [
                    {"name": "sample.html", "text": "<p>Complete attachment text.</p>"},
                ])
            with patch("fat_fish.integrations.text_files.fetch_bytes", new=AsyncMock(return_value=b"\x00\x01")):
                with self.assertRaises(UnsupportedMedia):
                    await upload_attachments(event, None, lambda: True)

    async def test_qq_caption_merges_with_file_and_waits_for_the_reader(self):
        import asyncio
        from fat_fish.communication.model import Account
        from test_communication import QQ, VerifiedIdentityTests

        fixture = VerifiedIdentityTests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.doCleanups)
        owner = Account(QQ, "31")
        fixture.ids.confirm_owner_challenge(owner, fixture.ids.issue_owner_challenge(owner))
        attachment = File(name="sample.html", url="https://example.qq.com/sample")
        source = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31",
                             ident="-77", text="", parts=[attachment])
        caption = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31",
                              ident="89", text="Please summarize this file.")
        started = asyncio.Event()
        parsed = asyncio.Event()
        responses = []

        async def read_file(event, *_):
            self.assertEqual(event.get_extra("_ffa_document_parts"), (attachment,))
            started.set()
            await parsed.wait()

        async def answer():
            self.assertTrue(parsed.is_set())
            responses.append("one reply")

        with patch("fat_fish.gateway.platform_gateway.upload_attachments", side_effect=read_file):
            first = asyncio.create_task(fixture.gateway.run(source, answer))
            async with asyncio.timeout(10):
                while not source.get_extra("_ffa_chat_turn"):
                    await asyncio.sleep(0.01)
                second = asyncio.create_task(fixture.gateway.run(caption, answer))
                await started.wait()
                self.assertEqual(responses, [])
                parsed.set()
                await asyncio.gather(first, second)
        self.assertEqual(responses, ["one reply"])

    async def test_qq_publication_observation_tracks_only_images_in_a_delivered_current_turn(self):
        from astrbot.core.agent.message import ImageURLPart, Message, TextPart
        from fat_fish.communication.model import Account
        from plugins.fat_fish_core.main import FatFishGuard
        from test_communication import QQ, VerifiedIdentityTests

        fixture = VerifiedIdentityTests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.doCleanups)
        owner = Account(QQ, "31")
        principal = fixture.ids.confirm_owner_challenge(owner, fixture.ids.issue_owner_challenge(owner))
        for number, has_image, delivered in ((61, False, True), (62, True, False), (63, True, True)):
            with self.subTest(has_image=has_image, delivered=delivered):
                ref = f"https://gchat.qpic.cn/image-{number}"
                event = NativeEvent(platform="aiocqhttp", instance=QQ.instance, sender="31", ident=str(number),
                                    text="这张图的笑点在哪？", parts=[Image(file=ref, url=ref)])
                message = convert(event)
                scope = ((principal, owner.storage_key), message.conversation.storage_key)

                async def deliver(result):
                    return delivered

                event.send = deliver

                async def bot_reply():
                    parts = [TextPart(text="这张图的笑点在哪？")]
                    if has_image:
                        parts.append(ImageURLPart(image_url={"url": ref}))
                    context = SimpleNamespace(messages=[Message(role="user", content=parts)])
                    await FatFishGuard.track_chat_request(None, event, context)
                    await event.send("哆啦A梦把普通道具拿来解决一个大难题。")

                await fixture.gateway.run(event, bot_reply)
                observation = fixture.gateway._recent_publication_images.observation(scope, (ref,))
                self.assertEqual(observation is not None, has_image and delivered)
                if observation:
                    self.assertEqual(observation.inputs, (message,))
                    self.assertIn("哆啦A梦", observation.text)

    async def test_deepseek_file_ids_only_enter_active_provider_payload(self):
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
        from fat_fish.integrations.text_files import MARKER, file_request, install_deepseek_files

        selected = SimpleNamespace(provider_config={"api_base": "https://api.deepseek.com/v1"})
        another = SimpleNamespace(provider_config=selected.provider_config)
        old = {"role": "user", "content": MARKER + " previous"}
        current = {"role": "user", "content": MARKER + " current"}

        async def prepare(_provider):
            messages = [dict(old), dict(current)]
            return {"model": "deepseek-flash", "messages": messages}, messages

        with patch.object(ProviderOpenAIOfficial, "_prepare_chat_payload", prepare):
            restore = install_deepseek_files()
            self.addCleanup(restore)
            token = file_request.set((selected, ("file-api-fixture",), lambda: True))
            try:
                _, messages = await ProviderOpenAIOfficial._prepare_chat_payload(selected)
                self.assertEqual(messages[0], old)
                self.assertEqual(messages[1]["content"][-1], {"type": "file", "file_id": "file-api-fixture"})
                _, messages = await ProviderOpenAIOfficial._prepare_chat_payload(another)
                self.assertEqual(messages, [old, current])
            finally:
                file_request.reset(token)

    async def test_provider_fixtures_reach_native_media_consumers(self):
        from PIL import Image as PillowImage

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            PillowImage.new("RGB", (16, 16), "blue").save(root / "pic.png")
            with wave.open(str(root / "voice.wav"), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(3200))
            ffmpeg = shutil.which("ffmpeg")
            self.assertIsNotNone(ffmpeg, "Put the pinned runtime's ffmpeg on PATH")
            subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-loop", "1",
                            "-i", str(root / "pic.png"), "-t", "0.2", "-pix_fmt", "yuv420p",
                            str(root / "movie.mp4")], check=True)
            (root / "notes.txt").write_text("fixture", encoding="utf-8")
            cases = {
                "image": lambda: Image(file=str(root / "pic.png")),
                "record": lambda: Record(file=str(root / "voice.wav")),
                "video": lambda: Video(file=str(root / "movie.mp4")),
                "file": lambda: File(name="notes.txt", file=str(root / "notes.txt")),
                "reply": lambda: Reply(id="r", sender_id="42", chain=[Image(file=str(root / "pic.png"))]),
                "forward": lambda: Node(uin="42", name="fixture", time=123, content=[Plain("转发正文")]),
            }
            for kind, component in cases.items():
                results = []
                for platform in ("aiocqhttp", "lark"):
                    with self.subTest(kind=kind, platform=platform):
                        native = NativeEvent(platform=platform, parts=[component()])
                        native.message_obj.message = native.parts
                        native.message_obj.message_str = native.message_str
                        native.track_temporary_local_file = Mock()
                        native.untrack_temporary_local_file = Mock()
                        message = convert(native)
                        self.assertTrue(message.media or message.reply_to)
                        stage = preprocess.PreProcessStage()
                        stage.config, stage.platform_settings, stage.stt_settings = {}, {}, {"enable": False}
                        config = SimpleNamespace(provider_wake_prefix="", provider_settings={})
                        with patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", return_value=str(root)), patch.object(
                            astr_main_agent, "_get_session_conv", new=AsyncMock(return_value=SimpleNamespace(history="[]"))
                        ):
                            await prepare_media(native, lambda: True, forward_reader=ForwardReader(),
                                                author_allowed=lambda _: True)
                            if kind == "record":
                                async def asr(path, *, allowed):
                                    self.assertTrue(allowed())
                                    with wave.open(str(path), "rb") as decoded:
                                        self.assertGreater(decoded.getnframes(), 0)
                                    return "测试转写"

                                with patch("fat_fish.integrations.voice_input.session_application_key",
                                           new=AsyncMock(return_value="fixture")), patch(
                                    "fat_fish.integrations.voice_input.DeepSeekChatBot.transcribe",
                                    new=AsyncMock(side_effect=asr),
                                ) as transcribe:
                                    self.assertTrue(await GroupMedia().transcribe(
                                        native, None, None, lambda: True, room="fixture"))
                                    transcribe.assert_awaited_once()
                            await stage.process(native)
                            req, _ = await astr_main_agent.collect_initial_request(native, None, config)
                        results.append((req.prompt, req.image_urls, [part.text for part in req.extra_user_content_parts]))
                self.assertEqual(len(results), 2)
                self.assertEqual(results[0], results[1])
                prompt, images, extras = results[0]
                if kind in {"image", "reply"}:
                    self.assertEqual(images, [str(root / "pic.png")])
                elif kind == "record":
                    self.assertIn("测试转写", prompt)
                elif kind == "video":
                    self.assertTrue(any("movie.mp4" in text for text in extras))
                elif kind == "file":
                    self.assertIn("[FFA_FILE_MATERIAL]", prompt)
                elif kind == "forward":
                    self.assertIn("转发正文", prompt)
