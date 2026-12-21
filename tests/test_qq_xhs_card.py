import json
import unittest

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
