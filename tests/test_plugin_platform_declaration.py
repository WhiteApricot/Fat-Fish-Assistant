import tempfile
import unittest
from pathlib import Path

from fat_fish_management.plugin_compatibility import inspect_package


SAMPLE = """
from astrbot.api.platform import register_platform_adapter, Platform
@register_platform_adapter("demo", "Demo", {"enable": False})
class Demo(Platform):
    pass
"""


class PlatformDeclaration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "metadata.yaml").write_text("name: demo_plugin\nversion: 1")

    def inspect(self, source=SAMPLE, **kwargs):
        (self.root / "main.py").write_text(source)
        options = {"platform_names": {"aiocqhttp"}, "plugin_names": {"other"}, **kwargs}
        return inspect_package(self.root, **options)

    def test_native_api(self):
        row = self.inspect()
        self.assertEqual(row["platform_adapters"], ["demo"])
        self.assertEqual(row["review"], [{"file": "main.py", "line": 3, "capability": "platform_adapter"}])

    def test_market_active_platform_requires_consent_and_unique_identity(self):
        for code in ("Demo()", "service.listen()"):
            with self.subTest(code=code):
                row = self.inspect(SAMPLE + code, market_review=True)
                self.assertEqual(row["review"], [{"file": "main.py", "line": 3, "capability": "platform_control"}])
                with self.assertRaisesRegex(ValueError, "重名"):
                    self.inspect(SAMPLE + code, market_review=True, platform_names={"demo"})

    def test_listener_owned_by_native_run(self):
        source = SAMPLE + "    async def run(self):\n        await ws.serve(handler)\n"
        row = self.inspect(source, market_review=True)
        self.assertEqual(row["review"][0]["capability"], "platform_adapter")
        with self.assertRaises(ValueError):
            self.inspect(source)
        for other in ("plugin.run()", "Demo()", "ws.serve(other)", "platform_registry.clear()",
                      "    async def initialize(self):\n        self.listen()"):
            with self.subTest(other=other):
                row = self.inspect(source + other, market_review=True)
                self.assertEqual(row["review"][0]["capability"], "platform_control")

    def test_listener_in_owned_helper_and_standalone_cli(self):
        source = "from .transport import Listener\n" + SAMPLE + """
    async def run(self):
        self.worker = Listener(self.config)
        await self.worker.open()
"""
        helper = """
class Listener:
    async def open(self):
        await ws.serve(handler)

async def main():
    worker = Listener(config)
    await worker.open()

if __name__ == "__main__":
    asyncio.run(main())
"""
        path = self.root / "transport.py"
        path.write_text(helper)
        self.assertEqual(self.inspect(source, market_review=True)["review"][0]["capability"],
                         "platform_adapter")
        for other in ("main()", "Listener(config)", "worker.open()", "service.bind(address)",
                      "from .transport import Listener as Alternate\nAlternate(config)"):
            with self.subTest(other=other):
                path.write_text(helper + other)
                self.assertEqual(self.inspect(source, market_review=True)["review"][0]["capability"],
                                 "platform_control")

    def test_core_alias(self):
        row = self.inspect(SAMPLE.replace("from astrbot.api.platform import register_platform_adapter, Platform",
            "from astrbot.core.platform.register import register_platform_adapter as register\n"
            "from astrbot.core.platform import Platform as Base").replace("Demo(Platform)", "Demo(Base)")
            .replace('@register_platform_adapter("demo", "Demo", {"enable": False})',
                     '@register(adapter_name="demo", desc="Demo")'))
        self.assertEqual(row["platform_adapters"], ["demo"])

    def test_no_known_inventory_no_exemption(self):
        for opts in ({"platform_names": None}, {"plugin_names": None}, {"platform_names": {"DeMo"}},
                     {"platform_names": "demo"}, {"plugin_names": ["demo_plugin_more"]},
                     {"plugin_names": ["demo"]}, {"installed": {"other": {
                         "platform_adapters": ["demo"], "routes": [], "commands": []}}}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.inspect(**opts)
        self.assertNotIn("platform_adapters", self.inspect("pass", platform_names=None))

    def test_unproven_declaration(self):
        for source in (SAMPLE.replace("astrbot.api.platform", "custom"),
                       SAMPLE.replace("astrbot.api.platform", ".astrbot.api.platform"),
                       SAMPLE.replace('"demo"', "config.name"), SAMPLE.replace("False", "True"),
                       SAMPLE.replace('"enable": False', '"id": "other"'),
                       SAMPLE.replace("False", "False, **cfg"),
                       SAMPLE.replace("@register", "register_platform_adapter = other\n@register"),
                       SAMPLE.replace("Demo(Platform)", "Demo(Other)"),
                       SAMPLE.replace("@register", "factory = register_platform_adapter\n@register"),
                       SAMPLE + SAMPLE[SAMPLE.index("@"):],
                       SAMPLE + "register_platform_adapter('other','other')"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.inspect(source)

    def test_existing_adapter_prefix_conflict(self):
        with self.assertRaises(ValueError):
            self.inspect("pass", installed={"demo_plugin_more": {"platform_adapters": ["another"], "routes": [], "commands": []}})

    def test_dangerous_operations_in_other_files(self):
        for source in ("client = Demo(...)", "context.platform_manager.platform_insts.append(adapter)",
                       "from astrbot.core.platform.register import platform_registry as registry\nregistry.clear()",
                       "platform_cls_map['demo'] = cls", "websockets.serve(callback)", "socket.bind(address)"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                (self.root / "extra.py").write_text(source)
                self.inspect()
