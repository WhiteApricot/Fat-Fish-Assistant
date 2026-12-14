import json
import unittest
from unittest.mock import patch

from fat_fish.integrations.bili_chat_card import card_text, DeepSeekChatBot, DeepSeekError


class BiliChatCardTests(unittest.IsolatedAsyncioTestCase):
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
            with patch.object(DeepSeekChatBot, "_request", side_effect=[result]):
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
