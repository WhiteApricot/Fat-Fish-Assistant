import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fat_fish.memory.health import memory_status


class MemoryHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "private").mkdir()
        (self.root / "data/config").mkdir(parents=True)
        self.switch = self.root / "private/ffa-living-memory.json"
        self.switch.write_text('{"enabled":true}')
        (self.root / "private/local-embedding-key.txt").write_text("fixture")
        ident = "feiyu-local-embedding"
        self.row = dict(id=ident, enable=True, provider_type="embedding", type="openai_embedding",
                        embedding_api_key="fixture", embedding_model="feiyu-bge-small-zh",
                        embedding_dimensions=512, embedding_api_base="http://127.0.0.1:6203/v1")
        (self.root / "data/config/astrbot_plugin_livingmemory_config.json").write_text(
            json.dumps({"provider_settings": {"embedding_provider_id": ident}}))
        self.bridge = NS(runtime=NS(ready=True))
        self.guard = NS(activated=True, star_cls=NS(memory_bridge=self.bridge))
        provider = object()
        plugin = NS(activated=True, star_cls=NS(config_manager={"provider_settings.embedding_provider_id": ident},
                                                initializer=NS(embedding_provider=provider)))
        self.context = NS(get_registered_star=lambda _: plugin, get_provider_by_id=lambda _: provider)
        self.http = self.enterContext(patch("fat_fish.memory.health.HTTPConnection"))
        self.response = self.http.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"status":"ok"}'

    async def status(self):
        (self.root / "data/cmd_config.json").write_text(json.dumps({"provider": [self.row]}))
        return await memory_status(self.root, self.guard, self.context)

    async def test_local_health_only(self):
        self.assertEqual(await self.status(), "ready")
        self.http.assert_called_once_with("127.0.0.1", 6203, timeout=0.5)
        self.http.return_value.request.assert_called_once_with("GET", "/health")
        self.response.status = 302
        self.assertEqual(await self.status(), "unavailable")
        self.http.return_value.request.side_effect = ConnectionRefusedError()
        self.assertEqual(await self.status(), "unavailable")

    async def test_state_and_invalid_config(self):
        self.switch.unlink()
        self.assertEqual(await self.status(), "unavailable")
        self.switch.write_text('{"enabled":false}')
        self.assertEqual(await self.status(), "disabled")
        self.switch.write_text("broken")
        self.assertEqual(await self.status(), "unavailable")
        self.switch.write_text('{"enabled":true}')
        self.bridge.runtime.ready = False
        self.assertEqual(await self.status(), "unavailable")
        self.bridge._startup = asyncio.Future()
        self.assertEqual(await self.status(), "starting")
        self.bridge._startup.set_result(None)
        self.bridge.runtime.ready = True
        self.row["embedding_api_base"] = "http://example.org:6203/v1"
        self.assertEqual(await self.status(), "unavailable")
        self.http.assert_not_called()
