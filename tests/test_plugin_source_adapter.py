import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fat_fish_management.plugin_adapter_draft import write_draft
from fat_fish_management.plugin_inventory import checksum, fingerprint
from fat_fish_management.plugin_overlay import UnavailablePlan
from fat_fish_management.plugin_source_adapter import compile_route, digest, evidence, prepare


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

    async def test_local_rules_are_deterministic(self):
        files = fingerprint(self.package)
        pairs = [("pic_", ".png"), ("plot-", "_small.jpg")]
        rows = []
        for values in (pairs, pairs[::-1]):
            row = dict(files=files, sha256=checksum(files), pending_patterns={"main.py": values})
            await prepare(self.root, self.package, row)
            self.assertTrue(row["route_local"])
            self.assertEqual(row["route_digest"], digest(row["route_code"]))
            self.assertEqual(set(compile_route(row["route_code"], pairs)), set(pairs))
            rows.append(row)
        self.assertEqual(*rows)
        self.worker._complete.assert_not_called()

    async def test_changed_package_does_not_commit_rule(self):
        row = dict(files=fingerprint(self.package), pending_patterns={"main.py": [("pic_", ".png")]})
        self.main.write_text("pass")
        with self.assertRaises(UnavailablePlan):
            await prepare(self.root, self.package, row)
        self.assertNotIn("route_digest", row)

    def test_only_single_field_names(self):
        for expr in ('"pic_" + uid + ".png"', '"pic_" + str(uid) + ".png"', '"pic_{}.png".format(uid)'):
            node = ast.parse(f"os.path.join(root, {expr})", mode="eval").body
            self.assertEqual(evidence(node), ("pic_", ".png"))
            self.assertIsNone(evidence(node, legacy=True))
        for expr in ('"pic_" + get_id() + ".png"', '"pic_{}.png".format(uid, group)',
                     'f"pic_{uid}_{group}.png"', 'f"../pic_{uid}.png"', 'f"pic_{uid}.py"',
                     '1 + x + 3', '"pic_{uid}.png".format(uid)'):
            self.assertIsNone(evidence(ast.parse(f"os.path.join(root, {expr})", mode="eval").body))

    def test_no_program_or_broader_rule(self):
        valid = 'def matches(name): return name.startswith("pic_") and name.endswith(".png")'
        for code in ("import os\n" + valid, "@test\n" + valid, valid.replace("pic_", ""),
                     valid.replace("name.endswith", "other.endswith"), valid + "\nrun()",
                     valid.replace("startswith", "remove"), valid.replace(".png", ".jpg")):
            with self.assertRaises(ValueError):
                compile_route(code, [("pic_", ".png")])
