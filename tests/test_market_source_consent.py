"""Deterministic local data paths apply silently; source use stays separately authorized."""
import asyncio
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_review as review, plugin_overlay as overlay
from fat_fish_management import plugin_data_plan as plan, plugin_adapter_draft as draft
from fat_fish_management import plugin_transaction as market
from fat_fish_management.plugin_inventory import inventory, fingerprint, checksum

MAIN = """
from pathlib import Path
STATE = Path(__file__).parent / "draws.json"
def save(data):
    with open(STATE, "w") as f:
        f.write(data)
"""


class LocalDataPlan(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = f = fixtures.Market()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.root = f.root
        f.manager._pm_lock = asyncio.Lock()
        f.code.write_text(MAIN)
        self.worker = SimpleNamespace(_complete=AsyncMock(return_value="must not be called"))
        self.enterContext(patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=self.worker))

    async def test_known_data_file_is_redirected_without_model_or_source_upload(self):
        await self.fixture.install()
        self.worker._complete.assert_not_called()
        row = inventory(self.root)["demo"]
        self.assertEqual(row["data_bindings"], {"STATE": "draws.json"})
        self.assertEqual(row["data_code"], plan.local_code({"STATE": "draws.json"}))
        item, = review.reviews(self.root)
        self.assertEqual(item["status"], "installed")
        self.assertEqual(item["adaptations"], [])
        module = ModuleType("data.plugins.demo.main")
        directory = self.fixture.manager.plugin_store_path / "demo"
        module.__file__ = str(directory / "main.py")
        module.STATE = directory / "draws.json"
        with patch.dict(sys.modules, {module.__name__: module}):
            for _ in range(2):
                overlay.aliases(self.root, "demo", module)
        self.assertEqual(module.STATE, self.root / "data/plugin_data/demo/draws.json")
        self.fixture.code.write_text(MAIN + "\n# updated")
        await self.fixture.install()
        self.worker._complete.assert_not_called()
        self.assertEqual(inventory(self.root)["demo"]["data_bindings"], {"STATE": "draws.json"})

    async def test_old_pending_request_cannot_generate_source_adapter(self):
        f = self.fixture
        row = market.inspect_package(f.package)
        review.remember(self.root, row)
        item, = review.reviews(self.root)
        self.assertEqual(item["adaptations"], [])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-adapt", "demo", row["sha256"], source_id=item["sha256"])
        self.worker._complete.assert_not_called()
        self.assertFalse(inventory(self.root))

    async def test_maintenance_request_is_inert_until_approved(self):
        f = self.fixture
        for allowed in (False, True):
            draft.request_draft(self.root, f.package, checksum(fingerprint(f.package)), ["main.py"], "test")
            row, = review.reviews(self.root)
            self.assertTrue(row["draft_only"])
            self.worker._complete.assert_not_called()
            action = "plugin-draft-allow" if allowed else "plugin-draft-deny"
            self.worker._complete.return_value = '"""scope"""\ndef test_adapter(): assert True'
            await asyncio.to_thread(review.action, self.root, action, "demo", row["sha256"], source_id=row["source_id"])
            self.assertFalse(review.reviews(self.root))
        self.worker._complete.assert_awaited_once()
        self.assertFalse(inventory(self.root))

    def test_only_unbundled_direct_writes_and_bounded_mapping(self):
        import ast
        self.assertEqual(plan.bindings(ast.parse(MAIN), {"draws.json": "asset"}), {})
        self.assertEqual(plan.bindings(ast.parse(MAIN.replace('"w"', '"r"')), {}), {})
        self.assertEqual(plan.bindings(ast.parse(MAIN.replace("draws.json", "../file.json")), {}), {})
        self.assertEqual(plan.bindings(ast.parse(MAIN), {}), {"STATE": "draws.json"})
        for invalid in ({}, {"STATE": "../escape.json"}, {"STATE": "font.py"}, {"bad-key": "x.json"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                plan.local_code(invalid)
        code = plan.local_code({"STATE": "draws.json"})
        plan.trial(code, {"STATE": "draws.json"})
        self.assertIn("data_dir / \"draws.json\"", code)
