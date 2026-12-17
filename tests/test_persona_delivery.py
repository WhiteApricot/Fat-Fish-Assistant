import unittest
from fat_fish.persona.private_persona import apply_affix, chat_lines


class PersonaDelivery(unittest.TestCase):
    def test_model_already_supplied_requested_ending(self):
        self.assertEqual(apply_affix("我查到了喵", "每句话后边都加一句喵"), "我查到了喵")
        self.assertEqual(apply_affix("看到了", "每句话后面加「收到」"), "看到了收到")

    def test_chat_preserves_quotes_and_code(self):
        self.assertEqual(chat_lines("第一句。第二句。"), "第一句\n第二句")
        self.assertEqual(chat_lines("他说“收到。稍等。”。知道了。"), "他说“收到。稍等。”\n知道了")
        for value in ["【系统】已执行。", "https://example.com/a。", "```abc。\n```"]:
            self.assertEqual(chat_lines(value), value)
