from pathlib import Path
import tempfile
import unittest

import yaml

from fat_fish_management.plugin_compatibility import inspect_package
from fat_fish_management.plugin_normalize import normalized_package
from fat_fish_management.plugin_transaction import inspect_offline


class PackageNormalization(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / "private"
        self.private.mkdir()
        self.source = self.root / "incoming"
        self.source.mkdir()
        self.meta = self.source / "metadata.yaml"
        self.main = self.source / "main.py"
        self.main.write_bytes(b"pass")
        self.meta.write_text("name: Wordle 猜单词\nversion: 1", encoding="utf-8")

    def test_only_staging_changes_and_offline_receipt_matches(self):
        cache = self.source / "__pycache__"
        cache.mkdir()
        bytecode = cache / "main.cpython-310.pyc"
        bytecode.write_bytes(b"untrusted")
        req = self.source / "requirements.txt"
        req.write_bytes("packaging>=1\r\n".encode("utf-16"))
        original = {p: p.read_bytes() for p in (self.meta, self.main, bytecode, req)}
        with normalized_package(self.source, self.private) as stage:
            self.assertTrue(stage.is_relative_to(self.private))
            self.assertFalse((stage / bytecode.relative_to(self.source)).exists())
            self.assertEqual((stage / req.name).read_bytes(), b"packaging>=1\r\n")
            meta = yaml.safe_load((stage / self.meta.name).read_bytes())
            self.assertEqual(meta["display_name"], "Wordle 猜单词")
            row = inspect_package(stage)
            self.assertEqual(row["name"], "Wordle_猜单词")
        self.assertFalse(stage.exists())
        self.assertEqual(row, inspect_offline(self.root, self.source))
        self.assertEqual(original, {p: p.read_bytes() for p in original})

    def test_unsafe_or_reserved_names_still_rejected(self):
        for name in ("fat fish core", "fat_fish_core", "../bad", "a/b", "class"):
            self.meta.write_text(f"name: {name}\nversion: 1")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "插件标识无效或属于受保护组件|插件元数据中的名称无效或与受保护组件重名"):
                inspect_offline(self.root, self.source)

    def test_native_files_and_standalone_bytecode_still_rejected(self):
        for filename in ("main.pyc", "__pycache__/bad.pyd", "bad.dll", "bad.pth"):
            path = self.source / filename
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"bad")
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "预编译"):
                inspect_offline(self.root, self.source)
            path.unlink()

    def test_risk_and_dependency_checks_still_run(self):
        self.main.write_bytes(b"os.system('command')")
        with self.assertRaisesRegex(ValueError, "main.py:1"):
            inspect_offline(self.root, self.source)
        (self.source / "requirements.txt").write_bytes("astrbot==3.5.13".encode("utf-16"))
        with self.assertRaisesRegex(ValueError, "requirements.txt"):
            inspect_offline(self.root, self.source)
        self.assertFalse(list(self.private.iterdir()))
