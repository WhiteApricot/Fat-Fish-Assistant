import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from fat_fish_management.plugin_labels import enrich_labels


class PluginLabels(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plugin = "astrbot_plugin_sample_app"
        self.digest = "a" * 64
        self.staged = self.root / "private/market-staged" / self.digest / "package"
        self.staged.mkdir(parents=True)
        self.meta = f"name: {self.plugin}\ndisplay_name: 轻量测试\nauthor: Test\n".encode()

    def labels(self, records=None):
        item = dict(plugin=self.plugin, sha256=self.digest)
        enrich_labels(self.root, records or {}, [item])
        self.assertEqual((item["plugin"], item["sha256"]), (self.plugin, self.digest))
        return item["display_name"], item["author"]

    def test_new_version_uses_staged_metadata(self):
        (self.staged / "metadata.yml").write_bytes(self.meta)
        self.assertEqual(self.labels({self.plugin: {"sha256": "b" * 64}}), ("轻量测试", "Test"))

    def test_installed_metadata_bound_to_receipt(self):
        file = self.root / "data/plugins" / self.plugin / "metadata.yaml"
        file.parent.mkdir(parents=True)
        file.write_bytes(self.meta)
        records = {self.plugin: {"sha256": self.digest, "files": {file.name: hashlib.sha256(self.meta).hexdigest()}}}
        self.assertEqual(self.labels(records), ("轻量测试", "Test"))
        file.write_bytes(self.meta.replace(b"Test", b"Changed"))
        self.assertEqual(self.labels(records), ("Sample App", ""))

    def test_fallback(self):
        self.assertEqual(self.labels(), ("Sample App", ""))
        file = self.staged / "metadata.yaml"
        for bad in (b"[", b"a" * 65537, b"\xff", self.meta.replace(self.plugin.encode(), b"other")):
            file.write_bytes(bad)
            self.assertEqual(self.labels(), ("Sample App", ""))
        for unsafe in (self.plugin, self.digest, "x" * 101, "test\u202eok", '"bad\\nname"'):
            file.write_text(f"name: {self.plugin}\ndisplay_name: {unsafe}\n", encoding="utf-8")
            self.assertEqual(self.labels(), ("Sample App", ""))

    def test_link_ignored(self):
        other = self.root / "other"
        other.write_bytes(self.meta)
        os.link(other, self.staged / "metadata.yaml")
        self.assertEqual(self.labels(), ("Sample App", ""))
