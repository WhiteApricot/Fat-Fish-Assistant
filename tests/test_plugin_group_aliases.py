from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fat_fish_management.plugin_compatibility import CommandSnapshot, inspect_package
from fat_fish_management.plugin_overlay import apply_aliases


class GroupAliasTests(unittest.TestCase):
    def test_group_and_alias_numbered_only_at_root(self):
        with TemporaryDirectory() as temp:
            stage = Path(temp)
            (stage / "metadata.yaml").write_text("name: fixture_plugin\nversion: 1")
            (stage / "main.py").write_text(
                "@filter.command_group(command_group_name='table', alias={'t'})\ndef root(): pass\n"
                "@root.group('next')\ndef child(): pass\n"
                "@child.command('list')\ndef leaf(): pass\n"
            )
            snapshot = CommandSnapshot(["table", "table1", "next", "list"])
            snapshot.record("peer", "t", ["t"])
            row = inspect_package(stage, reserved=snapshot)
            self.assertEqual(row["aliases"], {"table": "table2", "t": "t1"})
            self.assertEqual(set(row["commands"]), {"table2", "t1"})

    @unittest.skipUnless(find_spec("astrbot"), "requires the AstrBot runtime")
    def test_cached_group_paths_follow_root_rename(self):
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.filter.command_group import CommandGroupFilter

        shared = {"t"}
        root = CommandGroupFilter("table", shared)
        sub = CommandGroupFilter("next", {"n"}, parent_group=root)
        leaf = CommandFilter("list", {"l"}, parent_command_names=sub.get_complete_command_names())
        root.add_sub_command_filter(sub)
        sub.add_sub_command_filter(leaf)
        self.assertTrue(leaf.equals("t n l"))
        mapping = {"table": "table2", "t": "t1", "next": "next1", "list": "list1"}
        for item in (leaf, sub, root, sub, leaf, root):
            apply_aliases(SimpleNamespace(event_filters=[item]), mapping, CommandFilter)
        self.assertEqual(shared, {"t"})
        self.assertFalse(root.startswith("table next list"))
        self.assertTrue(root.startswith("table2 next list"))
        self.assertEqual(set(leaf.get_complete_command_names()), {
            f"{a} {b} {c}" for a in ("table2", "t1") for b in ("next", "n") for c in ("list", "l")
        })
        self.assertFalse(leaf.equals("t n l"))
