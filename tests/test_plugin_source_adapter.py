import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fat_fish_management.plugin_adapter_draft import write_draft
from fat_fish_management.plugin_inventory import checksum, fingerprint
from fat_fish_management.plugin_overlay import UnavailablePlan
from fat_fish_management.plugin_source_adapter import compile_route, prepare


class SourceAdapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "private").mkdir()
        self.package = self.root / "staging"
        self.package.mkdir()
        self.main = self.package / "main.py"
        self.main.write_text("def channel(event): return event['id']")
        (self.package / "settings.json").write_text("private-setting")
        self.worker = SimpleNamespace(_complete=AsyncMock())
        self.enterContext(patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=self.worker))

    def draft(self, keys):
        return write_draft(self.root, self.package, checksum(fingerprint(self.package)), keys, "shape mismatch")

    async def test_explicit_draft_never_loaded(self):
        self.worker._complete.return_value = '"""doc"""\ndef test_adapter():\n    assert False'
        out = await self.draft(["main.py"])
        self.assertEqual(out.suffixes[-2:], [".py", ".txt"])
        self.assertEqual(out.parent, self.root / "private/adapter-drafts")
        prompt = self.worker._complete.call_args.args[1]
        self.assertIn("def channel", prompt)
        self.assertNotIn("private-setting", prompt)
        self.assertFalse((self.root / "private/plugin-inventory.json").exists())

    async def test_reject_outside_sources_and_secrets(self):
        for keys in ([], ["../main.py"], ["settings.json"], ["main.py", "main.py"]):
            with self.assertRaises(ValueError):
                await self.draft(keys)
        self.main.write_text('token = "test-private"')
        with self.assertRaises(ValueError):
            await self.draft(["main.py"])
        self.worker._complete.assert_not_called()

    async def test_skip_and_stale_source(self):
        self.worker._complete.return_value = "SKIP"
        self.assertIsNone(await self.draft(["main.py"]))

        async def change(*args):
            self.main.write_text("pass")
            return "SKIP"

        self.worker._complete.side_effect = change
        with self.assertRaises(ValueError):
            await self.draft(["main.py"])

    async def test_unavailable_or_unsafe_is_not_an_approval(self):
        files = fingerprint(self.package)
        row = dict(files=files, sha256=checksum(files), pending_patterns={"main.py": [("pic_", ".png")]})
        for reply in ("def matches(name): return True", "not a function", None):
            self.worker._complete.return_value = reply
            with self.assertRaises(UnavailablePlan):
                await prepare(self.root, self.package, row)
            self.assertNotIn("route_digest", row)

    def test_no_program_or_broader_rule(self):
        valid = 'def matches(name): return name.startswith("pic_") and name.endswith(".png")'
        for code in ("import os\n" + valid, "@test\n" + valid, valid.replace("pic_", ""),
                     valid.replace("name.endswith", "other.endswith"), valid + "\nrun()",
                     valid.replace("startswith", "remove"), valid.replace(".png", ".jpg")):
            with self.assertRaises(ValueError):
                compile_route(code, [("pic_", ".png")])
