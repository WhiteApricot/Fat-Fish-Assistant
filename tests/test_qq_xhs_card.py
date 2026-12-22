from collections import OrderedDict
import json
from types import SimpleNamespace
import unittest

from fat_fish.gateway.chat_preparation import _parse_xhs_image_index
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.integrations.qq_xhs_card import card_links, miniapp_links


class CardLinksTests(unittest.TestCase):
    def test_onebot_json_miniapp_link(self):
        parts = [{"type": "json", "data": {"data": json.dumps({"meta": {"detail_1": {
            "appName": "小红书", "qqdocurl": "https://xhslink.com/o/Abc12",
            "url": "https://third-party.example/a",
        }}})}}]
        self.assertEqual(card_links(parts), {"https://xhslink.com/o/Abc12"})

    def test_miniapp_path_and_explicit_note(self):
        ident = "a" * 24
        self.assertEqual(miniapp_links({"appName": "小红书", "pagePath":
            f"pages/note/note?noteId={ident}&xsec_token=abc"}), {
            f"https://www.xiaohongshu.com/explore/{ident}?xsec_token=abc"})
        self.assertFalse(miniapp_links({"appName": "Other", "pagePath": f"pages/note/note?noteId={ident}"}))
        self.assertFalse(miniapp_links({"appName": "小红书", "url": "https://xhslink.com.bad.test/o/One"}))

    def test_plain_unrelated_text_is_not_used(self):
        self.assertFalse(card_links([{"type": "text", "data": {"text": "https://xhslink.com/o/Abc12"}}]))

    def test_parse_xhs_image_index_chinese_and_arabic(self):
        self.assertEqual(_parse_xhs_image_index("第二张图是啥内容"), "2")
        self.assertEqual(_parse_xhs_image_index("图二"), "2")
        self.assertEqual(_parse_xhs_image_index("第2张"), "2")
        self.assertEqual(_parse_xhs_image_index("看看封面图"), "1")
        self.assertEqual(_parse_xhs_image_index("首图写了什么"), "1")
        self.assertEqual(_parse_xhs_image_index("第三张片呢"), "3")
        self.assertIsNone(_parse_xhs_image_index("这篇笔记怎么说"))

    def test_recent_xhs_source_prefers_reply_to_message(self):
        gw = object.__new__(PlatformGateway)
        gw._recent_xhs_sources = OrderedDict()
        gw._recent_xhs_by_message = OrderedDict()
        msg1 = SimpleNamespace(
            message_id="m100",
            sender=SimpleNamespace(storage_key="sender-1"),
            conversation=SimpleNamespace(storage_key="conv-1"),
        )
        msg2 = SimpleNamespace(
            message_id="m200",
            sender=SimpleNamespace(storage_key="sender-1"),
            conversation=SimpleNamespace(storage_key="conv-1"),
        )
        gw._remember_xhs_source(msg1, "owner-1", "https://xhslink.com/o/First", message_ids=("card-1",))
        gw._remember_xhs_source(msg2, "owner-1", "https://xhslink.com/o/Second")
        self.assertEqual(gw._recent_xhs_source(msg2, "owner-1"), "https://xhslink.com/o/Second")
        self.assertEqual(gw._recent_xhs_source(msg2, "owner-1", reply_to="card-1"), "https://xhslink.com/o/First")
        self.assertEqual(gw._recent_xhs_source(msg2, "owner-1", reply_to="unknown"), "https://xhslink.com/o/Second")
