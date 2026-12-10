"""Contract test for the fixed official plugin and AstrBot FAISS storage."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, timedelta
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.memory.living_memory_adapter import open_living_memory


class EmbeddingFixture:
    def get_dim(self):
        return 3

    async def get_embedding(self, text):
        if text == "coffee keyword":
            raise TimeoutError("lexical-only fixture")
        return [2.0, 0.0, 0.0] if "coffee" in text else [0.0, 2.0, 0.0]


@unittest.skipUnless(find_spec("astrbot") and find_spec("astrbot_plugin_livingmemory"),
                     "Requires the fixed AstrBot and installed LivingMemory plugin")
class LivingMemoryBackendTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def open_engine(self, root):
        from astrbot.core.db.vec_db.faiss_impl.vec_db import FaissVecDB
        from astrbot_plugin_livingmemory.core.faiss_async_persist import install_async_persist
        from astrbot_plugin_livingmemory.core.managers.memory_engine import MemoryEngine

        provider = EmbeddingFixture()
        path = str(root / "living-memory.db")
        vector_db = FaissVecDB(path, str(root / "living-memory.index"), provider)
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(vector_db.close)
            await vector_db.initialize()
            persister = install_async_persist(vector_db.embedding_storage)
            self.assertIsNotNone(persister)
            engine = MemoryEngine(path, vector_db, config={"graph_memory_enabled": False, "atom_enabled": False})
            cleanup.push_async_callback(engine.close)
            cleanup.push_async_callback(persister.aclose)
            await engine.initialize()
            processor = SimpleNamespace(_call_llm_with_retry=AsyncMock(return_value='{"facts":["coffee preference"]}'))
            initializer = SimpleNamespace(ensure_initialized=AsyncMock(return_value=True), embedding_provider=provider,
                                          memory_engine=engine, memory_processor=processor)
            plugin = SimpleNamespace(_init_started=False, ffa_available=True, ffa_managed=True, initializer=initializer,
                                     config_manager={"provider_settings.embedding_provider_id": "fixture"})
            plugin.start_ffa_memory = lambda: setattr(plugin, "_init_started", True)
            entry = SimpleNamespace(star_cls=plugin, version="2.16.2", activated=True)
            context = SimpleNamespace(get_registered_star=lambda _: entry,
                                      get_provider_by_id=lambda key: provider if key == "fixture" else None)
            backend = await open_living_memory(context, {}, root)
            self.assertTrue(plugin._init_started)
            cleanup.callback(backend.close)
            yield backend, processor

    async def test_real_backend_keeps_card_identity_scope_expiry_and_restart(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        messages = [{"role": "user", "content": "coffee evidence keyword"}]
        expires = (date.today() + timedelta(days=1)).isoformat()
        async with self.open_engine(root) as (backend, processor):
            for scope, operation, card in (("one", "first", "card-a"), ("one", "second", "card-b"),
                                           ("two", "first", "card-c")):
                added = await asyncio.to_thread(backend.add, messages, scope, operation, infer=False,
                                               metadata={"card_id": card, "card_version": 1}, expiration_date=expires)
                self.assertEqual(len(added), 1)
            processor._call_llm_with_retry.assert_not_awaited()

            one = await asyncio.to_thread(backend.scan, "one")
            self.assertEqual({doc["metadata"]["card_id"] for doc in one}, {"card-a", "card-b"})
            self.assertEqual({doc["expiration_date"] for doc in one}, {expires})
            # Check retrieval semantics separately from the chat request deadline.
            matching = await asyncio.wait_for(backend._search("coffee", "two", 3), timeout=10)
            self.assertEqual([doc["metadata"]["card_id"] for doc in matching], ["card-c"])
            self.assertGreaterEqual(matching[0]["score_details"]["semantic_score"], .99)
            lexical = await asyncio.wait_for(backend._search_keywords("coffee keyword", "two", 3), timeout=10)
            self.assertEqual([doc["metadata"]["card_id"] for doc in lexical], ["card-c"])
            first, = await asyncio.to_thread(backend.scan, "one", "first")
            self.assertFalse(await asyncio.to_thread(backend.delete, first["id"], "two"))
            self.assertTrue(await asyncio.to_thread(backend.delete, first["id"], "one"))
            self.assertFalse(await asyncio.to_thread(backend.scan, "one", "first"))
            surviving_one = await asyncio.to_thread(backend.scan, "one", "second")
            surviving_two = await asyncio.to_thread(backend.scan, "two", "first")
            self.assertTrue(surviving_one[0]["indexed"])
            self.assertTrue(surviving_two[0]["indexed"])

            for scope, metadata in (("private", {}), ("group", {"ffa_speaker": "known-speaker"})):
                inferred, = await asyncio.to_thread(backend.add, messages, scope, "ordinary", metadata=metadata)
                self.assertEqual(inferred["memory"], "coffee preference")
                prompt = json.loads(processor._call_llm_with_retry.call_args.args[0])
                self.assertEqual(prompt["statement"], "coffee evidence keyword")
                self.assertEqual(prompt.get("speaker"), metadata.get("ffa_speaker"))
                recorded, = await asyncio.to_thread(backend.scan, scope, "ordinary")
                self.assertEqual(recorded["metadata"].get("ffa_speaker"), metadata.get("ffa_speaker"))

            known = {"ffa_known_facts": ["coffee preference"]}
            matches = await asyncio.to_thread(backend.add, messages, "private", "repeat", metadata=known)
            self.assertEqual(matches, [])
            self.assertFalse(await asyncio.to_thread(backend.scan, "private", "repeat"))
            self.assertEqual(json.loads(processor._call_llm_with_retry.call_args.args[0])["known_facts"],
                             ["coffee preference"])
            processor._call_llm_with_retry.return_value = '{"facts":["tea preference"]}'
            await asyncio.to_thread(backend.add, messages, "private", "distinct", metadata=known)
            distinct, = await asyncio.to_thread(backend.scan, "private", "distinct")
            self.assertEqual(distinct["memory"], "tea preference")
            self.assertNotIn("ffa_known_facts", distinct["metadata"])

        async with self.open_engine(root) as (reopened, _):
            self.assertEqual(await asyncio.to_thread(reopened.scan, "one", "second"), surviving_one)
            self.assertEqual(await asyncio.to_thread(reopened.scan, "two", "first"), surviving_two)
