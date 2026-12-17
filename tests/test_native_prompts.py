import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fat_fish.memory.native_prompts import prompts, EXTRACTION_PROMPT
from fat_fish.memory.living_memory_adapter import LivingMemoryAdapter


class NativePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_extraction_reads_saved_preference_and_reset(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = SimpleNamespace(path=Path(root) / "memory.sqlite")
            processor = AsyncMock()
            processor._call_llm_with_retry.return_value = '{"facts":[]}'
            backend = object.__new__(LivingMemoryAdapter)
            backend.processor = processor
            backend.prompt_file = Path(root) / "extraction-prompt.txt"
            key = dict(id=prompts(runtime, "prompts", {})["prompts"][0]["id"])
            self.assertEqual(prompts(runtime, "prompts/default", key)["content"], EXTRACTION_PROMPT)
            prompts(runtime, "prompts/update", dict(key, content="偏好简短原句"))
            self.assertTrue(prompts(runtime, "prompts/detail", key)["is_custom"])
            for bad in [dict(id="../x", content="test"), dict(key, content="password: hello"), dict(key, content=" ")]:
                with self.assertRaises(ValueError):
                    prompts(runtime, "prompts/update", bad)
            await backend._extract("测试", None, [])
            sent = processor._call_llm_with_retry.await_args.args[1]
            self.assertIn("偏好简短原句", sent)
            self.assertTrue(sent.endswith(EXTRACTION_PROMPT))
            prompts(runtime, "prompts/reset", key)
            await backend._extract("测试", None, [])
            self.assertEqual(processor._call_llm_with_retry.await_args.args[1], EXTRACTION_PROMPT)
