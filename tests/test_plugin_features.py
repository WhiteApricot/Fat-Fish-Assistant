"""Semantic warnings must not grant permissions or gate native installation."""
import ast
import unittest
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_features as features, plugin_review as review
from fat_fish_management.plugin_inventory import save
from fat_fish_management.plugin_compatibility import inspect_package


def detect(code):
    evidence = features.Signals()
    evidence.observe(ast.parse(code))
    return evidence.result()


MEMORY = """
@filter.on_llm_request()
def recall(req):
    memory_store.save_memory(req)
    req.system_prompt += search_memory(req)
"""


class SignalsTest(unittest.TestCase):
    def test_memory_requires_writing_and_recall(self):
        self.assertIn("memory", detect(MEMORY))
        for text in ("@filter.command('memory')\ndef memory(): pass",
                     "@filter.on_llm_request()\ndef inject_memory(): return get_memories()",
                     "def modelstatus(): return get_provider_by_id('memory')",
                     "def save_notes(): page.screenshot()"):
            self.assertNotIn("memory", detect(text))
            self.assertNotIn("screen", detect(text))

    def test_history_and_external_delivery_do_not_imply_recall(self):
        flags = detect("""
@filter.event_message_type(ALL)
def receive(event):
    save_message(event)
    client.post(url, json=message_data)
""")
        self.assertEqual(set(flags), {"archive", "external"})

    def test_capture_and_dispatch(self):
        flags = detect("""
@filter.llm_tool()
def run(tool_name, tool_args):
    return capture_screen()
""")
        self.assertEqual(set(flags), {"screen", "delegate"})

    def test_command_consumption_is_not_a_global_filter(self):
        self.assertEqual(detect("@filter.command('hi')\ndef hi(event): event.stop_event()"), [])
        self.assertIn("intercept", detect("@filter.event_message_type(ALL)\ndef hi(event): event.stop_event()"))

    def test_provider_switch_and_history(self):
        self.assertEqual(detect("path_manager.set_provider('embed')"), [])
        self.assertIn("model", detect("event.set_extra('selected_provider', target)"))
        self.assertIn("context", detect("@filter.on_llm_request()\ndef f(r): trim_context(r)"))

    def test_voice_requires_another_voice_provider(self):
        self.assertEqual(features.warnings(features.interactions("demo", ["voice"], {"demo": ["voice"]})), [])
        self.assertTrue(features.warnings(features.interactions("demo", ["voice"], {"other": ["voice"]})))

    def test_legacy_reader_ignores_tests_and_changed_code(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.code.write_text(MEMORY)
        row = inspect_package(fixture.package)
        self.assertEqual(features.scan(fixture.package, row["files"]), ["memory"])
        fixture.code.write_text(MEMORY + "\n# changed")
        self.assertFalse(features.scan(fixture.package, row["files"]))


class AdviceTest(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.code.write_text(MEMORY + "\nsecret='private_content'\nraise AssertionError()")
        self.row = inspect_package(fixture.package)
        self.root = fixture.root
        self.records = {"demo": self.row, "private_name": {**self.row, "name": "private_name"}}
        save(self.root, self.records)

    def test_display_and_analysis_do_not_change_approval(self):
        self.assertEqual(self.row["features"], ["memory"])
        self.assertIn("Living Memory", review.installation_notice(self.row, features.warnings({"memory": []})))
        item = review.reviews(self.root)[0]
        self.assertTrue(item["can_analyze"])
        self.assertFalse(item["can_approve"])
        self.assertIn("副本", item["warnings"][0])
        worker = AsyncMock()
        worker._complete.return_value = '{"decision":"deny","summary":"可能同时保存","suggestion":"查看两处记忆"}'
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=worker):
            review.action(self.root, "plugin-analyze", "demo", self.row["sha256"])
        prompt = worker._complete.await_args.args[1]
        self.assertIn("其他同类插件数", prompt)
        self.assertIn("Living Memory", prompt)
        for value in ("private_content", "private_name", "demo", "main.py"):
            self.assertNotIn(value, prompt)
        item = review.reviews(self.root)[0]
        self.assertEqual(item["status"], "installed")
        self.assertEqual(item["suggestion"], "查看两处记忆")
        self.assertFalse(review._path(self.root, "demo").exists())
        self.assertFalse(review._tools_file(self.root).exists())
        save(self.root, {"demo": self.row})
        self.assertFalse(review.reviews(self.root)[0]["suggestion"])

    def test_do_not_save_stale_analysis(self):
        async def changed(*args):
            save(self.root, {"demo": self.row})
            return '{"decision":"allow","summary":"建议只启用一套记忆"}'
        worker = AsyncMock()
        worker._complete.side_effect = changed
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=worker):
            with self.assertRaisesRegex(ValueError, "插件发生变化"):
                review.action(self.root, "plugin-analyze", "demo", self.row["sha256"])
        self.assertFalse(review._advice(self.root, "demo").exists())
