import json
import unittest
from unittest.mock import patch

from fat_fish.integrations.bili_chat_card import card_text, DeepSeekChatBot, DeepSeekError


class BiliChatCardTests(unittest.IsolatedAsyncioTestCase):
    def test_partial_video_requires_bound_safe_description_or_interaction(self):
        from fat_fish.integrations import bilibili_read
        from fat_fish.integrations.bili_chat_card import partial_video_material

        ref = bilibili_read.resolve("https://www.bilibili.com/video/BV1FAke00000")
        base = {"status": "partial", "authentication": "anonymous",
                "source": {"kind": "video", "url": ref.url, "native_id": ref.native_id},
                "metadata": {"title": "只有标题不够", "aid": "9", "first_cid": "16"}}
        sample = {"status": "sampled", "authentication": "anonymous", "comment_target": {"oid": "9", "type": 1},
                  "items": [{"id": "1", "text": "第一次见到这种修书手法"}, {"id": "2", "text": "password: secret"}]}
        self.assertEqual(partial_video_material(ref, dict(base, comments=sample)), {"评论样本": ["第一次见到这种修书手法"]})
        for change in ({}, {"description": "暂无简介。"}, {"description": "https://example.com/"},
                       {"description": "我女儿的私人情况"}, {"description": "提交的简介", "source": {}},
                       {"description": "可用的简介内容", "authentication": "unknown"},
                       {"comments": dict(sample, authentication="verified_bot")},
                       {"comments": dict(sample, comment_target={"oid": "8", "type": 1})},
                       {"danmaku": dict(sample, cid="17")}, {"comments": dict(sample, status="blocked")}):
            with self.subTest(change=change):
                self.assertEqual(partial_video_material(ref, {**base, **change}), {})

    async def test_summary_uses_verified_body_beyond_the_excerpt(self):
        body = "出门时晴天。午后突然下雨，最后改去图书馆看书。"
        data = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"summary": "午后因雨改去图书馆。"})}}]}
        for video in [False, True]:
            with patch.object(DeepSeekChatBot, "_request", return_value=data) as request:
                summary, excerpts = await card_text(body, video=video, key="fixture", allowed=lambda: True)
            self.assertIn("图书馆", summary)
            self.assertIn("字幕" if video else "动态", summary)
            self.assertEqual(excerpts, ("出门时晴天。",))
            args = request.await_args.kwargs["json_body"]
            self.assertNotIn("tools", args)
            self.assertIn(body, args["messages"][-1]["content"])

    async def test_failed_or_incomplete_summary_never_overwrites_card_with_receipt(self):
        for result in (DeepSeekError("unavailable"), {}, {"choices": [{"finish_reason": "length"}]},
                       {"choices": [{"finish_reason": "stop", "message": {"content": "not json"}}]}):
            with patch.object(DeepSeekChatBot, "_request", side_effect=[result, result]):
                self.assertEqual(await card_text("这是正文。还有后半部分。", video=False, key="fixture",
                                                allowed=lambda: True), (None, ()))
        with patch.object(DeepSeekChatBot, "_request") as request:
            for text in ["", None, "password: secret", "正文" * 6100]:
                self.assertEqual(await card_text(text, video=True, key="fixture", allowed=lambda: True), (None, ()))
            request.assert_not_called()

    def test_account_track_is_single_part_complete_and_source_bound(self):
        from fat_fish.integrations import bilibili_read
        from fat_fish.integrations.bili_chat_card import account_track_text
        from fat_fish.integrations.web_search import _bili_video_sample_provenance

        ref = bilibili_read.resolve("https://www.bilibili.com/video/BV1rUht6wEUW")
        part = {"number": 1, "cid": "23", "duration_seconds": 6}
        track = {"language": "ai-zh", "truncated": False, "sample_lines": 1, "total_lines": 1,
                 "sample": [{"start_seconds": 0, "end_seconds": 4, "text": "测试正文"}]}
        data = {"source": {"kind": "video", "native_id": ref.native_id, "url": ref.url},
                "status": "partial", "authentication": "verified_bot", "metadata": {"parts": [part]},
                "subtitles": track}
        self.assertEqual(account_track_text(ref, data), "测试正文")
        many = [{"start_seconds": i, "end_seconds": i+1, "text": "普通内容"} for i in range(10)]
        many[3]["text"] = "我女儿的情况"
        full = dict(data, subtitles=dict(track, sample=many, total_lines=10, sample_lines=10),
                    metadata={"parts": [dict(part, duration_seconds=10)]})
        self.assertNotIn("女儿", account_track_text(ref, full))
        many[3]["text"] = "password: secret"
        self.assertIsNone(account_track_text(ref, full))
        self.assertIn("已读到字幕正文", _bili_video_sample_provenance(data))
        self.assertNotIn("已读到字幕正文", _bili_video_sample_provenance({"subtitles": {"sample_lines": 1}}))
        for changes in ({"metadata": {"parts": [part, part]}}, {"authentication": "anonymous"},
                        {"source": {}}, {"subtitles": dict(track, total_lines=2)},
                        {"subtitles": dict(track, truncated=True)}):
            self.assertIsNone(account_track_text(ref, {**data, **changes}))

    async def test_account_summary_has_no_excerpts(self):
        result = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"summary": "讨论天气。"})}}]}
        with patch.object(DeepSeekChatBot, "_request", return_value=result):
            self.assertEqual(await card_text("下雨了。明天还会出太阳吗？", video=True, account=True,
                                             key="fixture", allowed=lambda: True), ("登录可见字幕摘要：讨论天气。", ()))

    async def test_rejected_summary_retries_once_without_sharing_rejected_text(self):
        def result(text):
            return {"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"summary": text})}}]}
        for bad in ("我丈夫的私人情况", ""):
            with patch.object(DeepSeekChatBot, "_request",
                              side_effect=[result(bad), result("作者强调应共同承担风险。")]) as call:
                summary, excerpts = await card_text("这段演讲主要讲风险如何分担。", video=True, account=True,
                                                    key="fixture", allowed=lambda: True)
                self.assertEqual(summary, "登录可见字幕摘要：作者强调应共同承担风险。")
                self.assertEqual(excerpts, ())
                self.assertEqual(call.await_count, 2)
                if bad:
                    self.assertNotIn(bad, str(call.await_args.kwargs["json_body"]["messages"]))

    async def test_long_safe_summary_is_kept_without_second_model_request(self):
        for text in ("这是概括。" * 51, "这是概括。" * 140):
            response = {"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"summary": text})}}]}
            with patch.object(DeepSeekChatBot, "_request", return_value=response) as request:
                summary, _ = await card_text("独立测试的视频正文", video=True, account=True,
                                             key="test", allowed=lambda: True)
                self.assertLessEqual(len(summary.encode()), 1024)
                self.assertTrue(summary.endswith("。"))
                self.assertIn(text[:255], summary)
                request.assert_awaited_once()

    async def test_objective_summary_survives_persona_budget(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fat_fish.persona.persona_reply import render

        text = "短视频中。" * 50 + "结束。"
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=text)))
        context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=provider),
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value=None)),
            persona_manager=SimpleNamespace(resolve_selected_persona=AsyncMock(
                return_value=(None, {"prompt": "仅私聊的人格"}, None, None))))
        args = (context, "room", "qq", {"内容": "测试"})
        self.assertEqual(await render(*args, instructions="提取摘要", notes="", summary_only=True), text)
        self.assertNotIn("仅私聊的人格", provider.text_chat.await_args.kwargs["system_prompt"])
        self.assertIsNone(await render(*args, instructions="回复", notes=""))
