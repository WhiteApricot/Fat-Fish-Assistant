import tempfile
import unittest
from pathlib import Path

from fat_fish_management.plugin_compatibility import inspect_package


IMPORT = """try:
    from astrbot.core.star.star_handler import EventType, star_handlers_registry
except ImportError:
    EventType = None
    """


class PluginBehavior(unittest.TestCase):
    def inspect(self, code):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "metadata.yaml").write_text("name: fixture_plugin\nversion: 1")
            (root / "main.py").write_text(code)
            return inspect_package(root)["review"]

    def test_reviewed_calls(self):
        for symbol in ("loop.create_task", "asyncio.create_task", "self._context.send_message",
                       "self.context.send_message", "context.send_message", "plugin.context.send_message",
                       "star_handlers_registry.get_handlers_by_event_type"):
            with self.subTest(symbol=symbol):
                self.assertEqual(self.inspect("\n" + symbol + "()"), [
                    {"file": "main.py", "line": 2, "capability": symbol.split(".")[-1]}
                ])

    def test_import_fallback(self):
        self.assertEqual(self.inspect(IMPORT + "star_handlers_registry = None"), [])

    def test_non_registry_assignment_and_os_query(self):
        self.assertEqual(self.inspect("self._registered_llm_tools = []\nname = platform.system()"), [])

    def test_dangerous_calls_and_writes(self):
        for code in ("os.system(command)", "sys.modules[name] = m", "other.create_task()", "bot.send_message()", "loop.create_task(eval(x))",
                     "self._context.send_message(bot.send_private_msg())",
                     "star_handlers_registry.clear()", "star_handlers_registry = None",
                     IMPORT + "star_handlers_registry[x] = None",
                     IMPORT + "host.star_handlers_registry = None",
                     IMPORT + "star_handlers_registry = replacement",
                     IMPORT + "star_handlers_registry = None\nstar_handlers_registry.update(x)"):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "main.py:"):
                self.inspect(code)
