"""Approval is tied to a visible source scope before model use and installation."""
import asyncio
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_review as review, plugin_overlay as overlay
from fat_fish_management import plugin_data_plan as plan, plugin_adapter_draft as draft
from fat_fish_management.plugin_inventory import inventory, fingerprint, checksum

CODE = 'def adapt(data_dir): return {"STATE": data_dir / "draws.json"}'
MAIN = """
from pathlib import Path
STATE = Path(__file__).parent / "draws.json"
def save(data):
    with open(STATE, "w") as f:
        f.write(data)
"""


class Consent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = f = fixtures.Market()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.root = f.root
        f.manager._pm_lock = asyncio.Lock()
        f.code.write_text(MAIN)
        self.worker = SimpleNamespace(_complete=AsyncMock(return_value=CODE))
        self.enterContext(patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=self.worker))

    async def pending(self):
        with self.assertRaises(overlay.PendingReview):
            await self.fixture.install()
        self.worker._complete.assert_not_called()
        self.assertFalse(inventory(self.root))
        item, = review.reviews(self.root)
        self.assertIn("main.py", str(item["adaptations"]))
        self.assertEqual(item["review_level"], "confirm")
        return item["sha256"], item["source_id"]

    def approve(self, digest, token):
        with patch("fat_fish_management.plugin_resume.result", return_value="queued"):
            return review.action(self.root, "plugin-adapt", "demo", digest, source_id=token)

    async def test_consent_approval_replay_and_scope(self):
        digest, token = await self.pending()
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-approve", "demo", digest)
        with self.assertRaises(ValueError):
            self.approve(digest, "a" * 64)
        self.worker._complete.assert_not_called()
        result = await asyncio.to_thread(self.approve, digest, token)
        self.assertTrue(result["ok"])
        self.assertNotIn("f.write", self.worker._complete.call_args.args[1])
        with self.assertRaises(ValueError):
            self.approve(digest, token)
        await self.fixture.install()
        module = ModuleType("data.plugins.demo.main")
        directory = self.fixture.manager.plugin_store_path / "demo"
        module.__file__ = str(directory / "main.py")
        module.STATE = directory / "draws.json"
        with patch.dict(sys.modules, {module.__name__: module}):
            for _ in range(2):
                overlay.aliases(self.root, "demo", module)
        self.assertEqual(module.STATE, self.root / "data/plugin_data/demo/draws.json")
        self.worker._complete.assert_awaited_once()
        self.fixture.code.write_text(MAIN + "\n# updated")
        with self.assertRaises(overlay.PendingReview):
            await self.fixture.install()
        self.worker._complete.assert_awaited_once()

    async def test_stale_package(self):
        digest, token = await self.pending()
        (self.root / "private/market-staged" / digest / "package/main.py").write_text("pass")
        self.assertFalse((await asyncio.to_thread(self.approve, digest, token))["ok"])
        self.worker._complete.assert_not_called()

    async def test_reject_unsafe_model_results(self):
        digest, token = await self.pending()
        self.worker._complete.side_effect = ["import os\n" + CODE, CODE.replace("draws.json", "../file")]
        self.assertFalse((await asyncio.to_thread(self.approve, digest, token))["ok"])
        self.assertEqual(self.worker._complete.await_count, 2)
        self.assertFalse(inventory(self.root))
        self.assertEqual(review.reviews(self.root)[0]["status"], "pending")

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

    def test_only_unbundled_direct_writes(self):
        import ast
        self.assertFalse(plan.bindings(ast.parse(MAIN), {"draws.json": "asset"}))
        self.assertFalse(plan.bindings(ast.parse(MAIN.replace('"w"', '"r"')), {}))
        self.assertFalse(plan.bindings(ast.parse(MAIN.replace("draws.json", "../file.json")), {}))
