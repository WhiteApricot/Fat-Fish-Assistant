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
