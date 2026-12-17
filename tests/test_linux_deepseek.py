"""Offline configuration of the Linux conversation provider."""
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest


@unittest.skipUnless(os.name == "posix", "Linux file permissions")
class DeepSeekSetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.instance = Path(tmp.name).resolve()
        self.private = self.instance / "private"
        self.private.mkdir(mode=0o700)
        (self.instance / "instance.json").write_text("{}")
        self.key = self.private / "deepseek-key.txt"
        self.key.write_text("synthetic-secret")
        self.key.chmod(0o600)
        self.config = self.instance / "data/cmd_config.json"
        self.config.parent.mkdir()
        self.embedding = {"id": "embedding", "provider_type": "embedding"}
        self.config.write_text(json.dumps({"provider": [self.embedding]}))
        script = Path(__file__).resolve().parents[1] / "Linux/configure-deepseek.py"
        self.setup_model = runpy.run_path(str(script))["configure"]

    def test_preserves_embedding_and_keeps_credentials_out_of_json(self):
        before = self.config.read_bytes()
        self.setup_model(self.instance)
        first = self.config.read_bytes()
        self.setup_model(self.instance)
        self.assertEqual(self.config.read_bytes(), first)
        self.assertNotIn(b"synthetic-secret", first)
        data = json.loads(first)
        self.assertEqual(data["provider"][0], self.embedding)
        self.assertEqual(data["provider_sources"][0]["key"], ["$DEEPSEEK_API_KEY"])
        self.assertEqual(data["agent_runner"]["config"]["model"]["provider_id"], "fat-fish-chat")
        backup, = (self.private / "config-history").glob("*/cmd_config.json")
        self.assertEqual(backup.read_bytes(), before)

    def test_refuses_exposed_key_live_instance_and_other_models(self):
        before = self.config.read_bytes()
        self.key.chmod(0o644)
        with self.assertRaises(ValueError):
            self.setup_model(self.instance)
        self.key.chmod(0o600)
        (self.private / "RUNNING").touch()
        with self.assertRaises(ValueError):
            self.setup_model(self.instance)
        self.assertEqual(self.config.read_bytes(), before)
        (self.private / "RUNNING").unlink()
        self.config.write_text('{"provider":[{"id":"other","provider_type":"chat_completion"}]}')
        with self.assertRaises(ValueError):
            self.setup_model(self.instance)
