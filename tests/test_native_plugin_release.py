"""Optional packages stay pinned and absent unless explicitly selected."""
import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from fat_fish_management import dependencies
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

    def test_debounce_patch_checks_both_hashes_and_preserves_plugin_defaults(self):
        def schema(hint):
            field = dict(default=False, type="bool", hint=hint)
            return json.dumps({"debounce": {"items": {"enable_adaptive_debounce": field}}},
                              ensure_ascii=False).encode()

        before = schema("fixture")
        after = schema("根据消息长度、结尾标点和连续短句动态调整等待时间，适合不支持输入状态通知的平台。新增消息不会刷新单轮总等待上限。")
        hashes = tuple(hashlib.sha256(data).hexdigest() for data in (before, after))
        with tempfile.TemporaryDirectory() as folder:
            plugin = Path(folder)
            path = plugin / "_conf_schema.json"
            path.write_bytes(before)
            with self.assertRaisesRegex(ValueError, "Unexpected"):
                dependencies.patch_debounce_hint(plugin)
            with patch.object(dependencies, "_DEBOUNCE_SCHEMA", (hashes[0], "0" * 64)):
                with self.assertRaisesRegex(ValueError, "result mismatch"):
                    dependencies.patch_debounce_hint(plugin)
                self.assertEqual(path.read_bytes(), before)
            with patch.object(dependencies, "_DEBOUNCE_SCHEMA", hashes):
                dependencies.patch_debounce_hint(plugin)
                self.assertEqual(path.read_bytes(), after)
                dependencies.patch_debounce_hint(plugin)
                self.assertEqual(path.read_bytes(), after)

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
