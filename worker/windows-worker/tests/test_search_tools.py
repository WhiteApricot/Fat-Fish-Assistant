from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_worker import search_tools as tools


class SearchTools(unittest.TestCase):
    def test_missing(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tools, "_BIN", Path(tmp)):
            root = Path(tmp)
            item = root / "test.txt"
            item.touch()
            self.assertIsNone(tools.fd_walk(root, 1, [10], {}, set()))
            self.assertIsNone(tools.rg_files([item], ["test"]))

    def test_disappearing_entry_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(tools, "_run", return_value=[root / "gone"]):
                self.assertIsNone(tools.fd_walk(root, 2, [10], {}, set()))
                self.assertIsNone(tools.fd_walk(root, 2, [1], {}, set()))

    @unittest.skipUnless((tools._BIN / "fd.exe").exists() and (tools._BIN / "rg.exe").exists(),
                         "requires bundled Windows search tools")
    def test_bundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "空 目录"
            folder.mkdir()
            (root / ".git").mkdir()
            item = root / "测试.txt"
            item.write_text("Sample测试", encoding="utf-8")
            budget = [20]
            rows = tools.fd_walk(root, 2, budget, {}, {".git"})
            self.assertEqual(dict(rows), {root: [item.name], folder: []})
            self.assertEqual(budget, [17])
            self.assertEqual(tools.rg_files([item], ["sample测试"]), {item})
            self.assertEqual(tools.rg_files([item], [".*"]), set())
            self.assertIsNone(tools.rg_files([folder], ["test"]))
