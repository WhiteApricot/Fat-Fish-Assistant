"""Optional packages stay pinned and absent unless explicitly selected."""
import tempfile
import unittest
from pathlib import Path

from fat_fish_management.dependencies import selected_sources
from fat_fish_management.instance import seal_release, verify_plugins


class NativePackageTest(unittest.TestCase):
    def test_opt_in(self):
        source = dict(name="demo", target="plugins/demo", archive_sha256="a"*64,
                      optional_plugin=True)
        self.assertEqual(selected_sources([source], []), [])
        self.assertEqual(selected_sources([source], ["demo"]), [source])
        for invalid in (dict(optional_plugin=False), dict(target="plugins/fat_fish_guard"),
                        dict(archive_sha256=""), dict(name="../other")):
            row = {**source, **invalid}
            with self.assertRaises(ValueError):
                selected_sources([row], [row["name"]])
        with self.assertRaises(ValueError):
            selected_sources([source, source], ["demo"])

    def test_overlay_refuses_unpinned_code(self):
        with tempfile.TemporaryDirectory() as d:
            instance = Path(d)
            release = instance / "data"
            path = release / "plugins/demo/main.py"
            path.parent.mkdir(parents=True)
            path.write_text("pass")
            seal_release(release)
            verify_plugins(instance, release)
            path.with_name("unknown.py").write_text("pass")
            with self.assertRaisesRegex(ValueError, "Unmanaged"):
                verify_plugins(instance, release)
            path.write_text("pass\n")
            with self.assertRaisesRegex(ValueError, "differs"):
                verify_plugins(instance, release)
