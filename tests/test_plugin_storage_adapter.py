"""Plugin-local image output redirection never changes an installed file."""
import os
import stat
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish_management.plugin_inventory import checksum, fingerprint
from fat_fish_management.plugin_storage_adapter import apply, detect


MAIN = """
import os
from .paint import Paint
def init():
    return Paint(os.path.dirname(__file__))
"""
PAINT = """
import os
from PIL import Image
class Paint:
    def __init__(self, root):
        self.source = os.path.join(root, 'template.jpg')

    def render(self):
        img = Image.open(self.source)
        temp = os.path.join(os.path.dirname(self.source), 'sample.png')
        img.save(temp)
        return temp
"""


class StorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.plugin = self.root / "data/plugins/paint_fixture"
        self.plugin.mkdir(parents=True)
        self.out = self.root / "data/plugin_data/paint_fixture"
        (self.plugin / "template.jpg").write_bytes(b"fixture")
        (self.plugin / "main.py").write_text(MAIN)
        (self.plugin / "paint.py").write_text(PAINT)
        self.main, self.paint = modules = [ModuleType("data.plugins.paint_fixture." + key)
                                           for key in ("main", "paint")]
        for child in modules:
            child.__file__ = str(self.plugin / (child.__name__.split(".")[-1] + ".py"))
            child.os = os
        context = patch.dict(sys.modules, {child.__name__: child for child in modules})
        context.start()
        self.addCleanup(context.stop)
        files = fingerprint(self.plugin)
        self.row = dict(name=self.plugin.name, files=files, sha256=checksum(files),
                        adapter="data_directory", managed_storage=detect(self.plugin, files))

    def test_only_exact_output_of_private_module(self):
        self.assertEqual(self.row["managed_storage"], {"paint.py": ["sample.png"]})
        apply(self.root, self.plugin, self.row, self.main)
        proxy = self.paint.os
        apply(self.root, self.plugin, self.row, self.main)
        self.assertIs(proxy, self.paint.os)
        self.assertIs(self.main.os, os)
        self.assertIs(proxy.remove, os.remove)
        self.assertEqual(proxy.path.join(self.plugin, "template.jpg"), str(self.plugin / "template.jpg"))
        self.assertEqual(proxy.path.join(self.root, "sample.png"), str(self.root / "sample.png"))
        self.assertEqual(os.path.join(self.plugin, "sample.png"), str(self.plugin / "sample.png"))
        output = Path(proxy.path.join(self.plugin, "sample.png"))
        self.assertEqual(output, self.out / "sample.png")
        output.write_bytes(b"unfinished")
        self.assertEqual(fingerprint(self.plugin), self.row["files"])

    def test_old_dynamic_receipt_remains_scoped_after_upgrade(self):
        from fat_fish_management.plugin_source_adapter import digest
        source = PAINT.replace("'sample.png'", "f'old_{uid}.png'").replace(
            "return temp", "img.save(os.path.join(os.path.dirname(self.source), 'new_{}.png'.format(uid)))")
        (self.plugin / "paint.py").write_text(source)
        files = fingerprint(self.plugin)
        code = 'def matches(name): return name.startswith("old_") and name.endswith(".png")'
        self.row.update(files=files, sha256=checksum(files), route_code=code,
                        route_digest=digest(code), managed_storage={})
        apply(self.root, self.plugin, self.row, self.main)
        join = self.paint.os.path.join
        self.assertEqual(Path(join(self.plugin, "old_1.png")), self.out / "old_1.png")
        self.assertEqual(Path(join(self.plugin, "new_1.png")), self.plugin / "new_1.png")
        with self.assertRaises(ValueError):
            apply(self.root, self.plugin, {**self.row, "route_digest": "x"}, self.main)

    def test_reject_invalid_evidence(self):
        for source in (PAINT.replace("sample.png", "../escape.png"), PAINT.replace("sample.png", "font.py"),
                       PAINT.replace("sample.png", "template.jpg"), PAINT.replace("'sample.png'", "dynamic"),
                       PAINT.replace("img.save", "obj.save"), PAINT.replace("dirname", "abspath"),
                       PAINT.replace("os.path.dirname(self.source)", "other")):
            with self.subTest(source=source):
                (self.plugin / "paint.py").write_text(source)
                self.assertIsNone(detect(self.plugin, fingerprint(self.plugin)))

    def test_receipt_and_origin_checks(self):
        apply(self.root, self.plugin, {**self.row, "adapter": ""}, self.main)
        self.assertIs(self.paint.os, os)
        for invalid in (dict(sha256="a"*64), dict(managed_storage={"paint.py": ["extra.png"]}),
                        dict(name="another_plugin")):
            with self.assertRaises(ValueError):
                apply(self.root, self.plugin, {**self.row, **invalid}, self.main)
        self.paint.__file__ = str(self.root / "paint.py")
        with self.assertRaises(ValueError):
            apply(self.root, self.plugin, self.row, self.main)
        self.assertIs(self.paint.os, os)

    def test_changed_package_is_not_adapted(self):
        (self.plugin / "paint.py").write_text(PAINT + "# newer version")
        with self.assertRaises(ValueError):
            apply(self.root, self.plugin, self.row, self.main)
        self.assertIs(self.paint.os, os)

    def test_recheck_output_on_every_join(self):
        apply(self.root, self.plugin, self.row, self.main)
        dest = Path(self.paint.os.path.join(self.plugin, "sample.png"))
        lstat = Path.lstat
        for target, mode, links, flags in ((dest, stat.S_IFREG, 2, 0),
                                           (dest, stat.S_IFLNK, 1, 0),
                                           (dest.parent, stat.S_IFDIR, 1, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            def linked(path):
                if path == target:
                    return SimpleNamespace(st_mode=mode, st_nlink=links, st_file_attributes=flags)
                return lstat(path)

            with patch.object(Path, "lstat", linked), self.assertRaises(ValueError):
                self.paint.os.path.join(self.plugin, "sample.png")
        self.assertEqual((self.plugin / "template.jpg").read_bytes(), b"fixture")
