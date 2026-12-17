import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fat_fish.memory.gateway_runtime import GatewayMemory, MEMORY_CONFIG
from fat_fish.memory.page_api import ManagedPage
from fat_fish.memory.runtime import MemoryRuntime, Scope


class NativeSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = root / MEMORY_CONFIG
        self.original = dict(enabled=True, model="protected-model", content_cards=True, cutover_at=1)
        self.file.write_text(json.dumps(self.original), encoding="utf-8")
        self.bridge = GatewayMemory(SimpleNamespace(path=root / "chat.json"))
        self.bridge.settings = self.bridge.options()
        self.runtime = self.bridge.runtime = MemoryRuntime(root / "test.db", None)
        self.runtime._init()
        self.runtime.backend = Mock()
        self.scope = Scope("local", "ffa", "private", "owner")
        self.bridge.dashboard_scope = Mock(return_value=(self.scope, "owner-ref"))
        core = SimpleNamespace(activated=True, star_cls=SimpleNamespace(memory_bridge=self.bridge))
        context = SimpleNamespace(get_registered_star=lambda name: core)
        self.page = ManagedPage(SimpleNamespace(context=context), ())

    async def save(self, **changes):
        values = {"recall_engine." + k: v for k, v in changes.items()}
        return await self.page.dispatch_native("config/update", "admin", {"values": values})

    async def read(self):
        data = await self.page.dispatch_native("config", "admin", {"lang": "zh"})
        section, = data["sections"]
        self.assertEqual(section["key"], "recall_engine")
        self.assertNotIn("protected-model", str(data))
        return {f["path"]: f["value"] for f in section["fields"] if f["type"] == "int"}

    async def test_native_schema_live_limits_and_persistence(self):
        baseline = await self.read()
        self.assertEqual(baseline["recall_engine.top_k"], 5)
        self.assertEqual(len(baseline), 4)
        updates = dict(top_k=2, scope_limit=1, token_budget=1024, recall_parallel=4)
        result = await self.save(**updates)
        self.assertEqual(result["values"], await self.read())
        self.assertEqual(self.bridge.options(), {**self.original, **updates})
        self.assertEqual(self.bridge.settings, self.bridge.options())
        for name, value in updates.items():
            self.assertEqual(getattr(self.runtime, name), value)
        await self.runtime.set_enabled(self.scope, True)
        self.runtime.backend.search.return_value = []
        await self.runtime.recall("query", (self.scope,))
        self.runtime.backend.search.assert_called_once_with("query", self.scope.namespace, 2)

    async def test_reject_unknown_invalid_and_mixed_updates_atomically(self):
        for bad in (False, 0, 51, "5", 2.5, None):
            with self.assertRaises(ValueError):
                await self.save(top_k=bad, token_budget=100)
        for key in ("model", "cutover_at", "enabled", "bot_namespace", "content_cards"):
            with self.assertRaises(NotImplementedError):
                await self.save(top_k=2, **{key: 1})
        with self.assertRaises(ValueError):
            await self.save()
        self.assertEqual(self.bridge.options(), self.original)
        self.assertEqual(self.runtime.top_k, 5)

    async def test_recheck_owner_and_reject_disabled_scope(self):
        self.bridge.dashboard_scope.side_effect = [(self.scope, "owner-ref"), (self.scope, "owner-ref"),
                                                   (self.scope, "replacement")]
        with self.assertRaises(PermissionError):
            await self.save(top_k=4)
        self.bridge.dashboard_scope.side_effect = None
        await self.runtime.set_enabled(self.scope, False)
        with self.assertRaises(PermissionError):
            await self.save(top_k=4)
        self.assertEqual(self.bridge.options(), self.original)

    async def test_atomic_failure_and_external_edit(self):
        with patch.object(Path, "replace", side_effect=OSError("storage offline")):
            with self.assertRaises(OSError):
                await self.save(top_k=2)
        self.assertEqual(self.bridge.options(), self.original)
        external = dict(self.original, model="changed")
        self.file.write_text(json.dumps(external), encoding="utf-8")
        with self.assertRaises(LookupError):
            await self.save(top_k=2)
        self.assertEqual(self.runtime.top_k, 5)
        self.assertEqual(self.bridge.options(), external)

    async def test_independent_updates_are_serialized(self):
        await self.read()
        await asyncio.gather(self.save(top_k=7), self.save(token_budget=800))
        self.assertEqual(self.bridge.options(), dict(self.original, top_k=7, token_budget=800))
        self.assertEqual((self.runtime.top_k, self.runtime.token_budget), (7, 800))
