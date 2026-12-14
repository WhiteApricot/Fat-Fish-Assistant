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

    def test_immediate_await_is_not_a_detached_task(self):
        self.assertEqual(self.inspect("async def f(): await asyncio.create_task(work())"), [])
        self.assertTrue(self.inspect("async def f(): asyncio.create_task(work())"))
        with self.assertRaises(ValueError):
            self.inspect("async def f(): await asyncio.create_task(eval(text))")

    def test_local_registry_names(self):
        self.assertEqual(self.inspect("def build():\n llm_tools = [x]\n llm_tools.append(y)\n from . import api"), [])
        for code in ("def f():\n llm_tools = []\n from host import llm_tools\n llm_tools.append(y)",
                     "llm_tools.append(x)", "llm_tools = []", "def f(): global llm_tools; llm_tools = []",
                     "def f(): self.llm_tools = []", "def f(): llm_tools[0] = []"):
            with self.assertRaises(ValueError):
                self.inspect(code)

    def test_history_and_local_calls_require_review(self):
        for expr in ("bot.call_action('get_group_msg_history')", "asyncio.get_running_loop().create_task(x)"):
            self.assertTrue(self.inspect(expr))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "metadata.yaml").write_text("name: fixture_plugin\nversion: 1")
            (root / "helper.py").write_text("def send_message(): pass\nclass Local:\n def set_provider(self): pass")
            main = root / "main.py"
            main.write_text("from . import helper\nhelper.send_message()")
            self.assertEqual(inspect_package(root)["review"][0]["capability"], "local_send_message")
            main.write_text("from .helper import Local\nself.provider = Local()\nself.provider.set_provider()")
            self.assertEqual(inspect_package(root)["review"][0]["capability"], "local_set_provider")
            for code in ("from . import unknown\nunknown.send_message()",
                         "from . import helper\nhelper = bot\nhelper.send_message()",
                         "from . import helper\nhelper.send_private_msg()"):
                main.write_text(code)
                with self.assertRaises(ValueError):
                    inspect_package(root)

    def test_bundled_dashboard_is_immutable(self):
        source = "from astrbot.core.dashboard_assets import resolve_dashboard_dist as dist\n"
        self.assertEqual(self.inspect(source + "index.read_text()"), [])
        self.assertEqual(self.inspect("data_file.write_text(value)"), [])
        for op in ("write_text(value)", "write_bytes(data)", "unlink()"):
            with self.assertRaisesRegex(ValueError, "控制台"):
                self.inspect(source + "index." + op)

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
