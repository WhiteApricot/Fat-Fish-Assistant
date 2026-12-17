import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fat_fish_management import plugin_dialog as dialog
from fat_fish_management.plugin_inventory import save
from fat_fish_management.plugin_review import action


class LinkDialogTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "private").mkdir()
        self.file = self.root / "data/plugins/example/main.py"
        self.file.parent.mkdir(parents=True)
        self.file.write_text("""
@filter.event_message_type(ALL)
async def parse(event):
    url = parse_url(event)
    event.stop_event()

@filter.command("search")
async def search(event):
    url = parse_url(event)
    event.stop_event()
""", encoding="utf8")
        self.row = dict(name="example", features=["intercept"], sha256="a" * 64,
                        files={"main.py": hashlib.sha256(self.file.read_bytes()).hexdigest()})
        save(self.root, {"example": self.row})

    def apply(self, enable=True):
        return action(self.root, "plugin-dialog-on" if enable else "plugin-dialog-off",
                      "example", self.row["sha256"])

    def test_consent_binding_and_removal(self):
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh") as launcher:
            worker = launcher.return_value
            worker._complete = AsyncMock(return_value='{"parse":"standalone_link"}')
            self.assertEqual(dialog.candidates(self.root, self.row), ["parse"])
            self.assertFalse(dialog.active_handlers(self.root, self.row))
            worker._complete.assert_not_called()
            self.assertTrue(self.apply()["ok"])
            worker._complete.assert_awaited_once()
            self.assertEqual(dialog.active_handlers(self.root, self.row), {"parse"})
            self.assertFalse(dialog.active_handlers(self.root, dict(self.row, sha256="b" * 64)))
            self.file.write_text("# changed")
            self.assertFalse(dialog.active_handlers(self.root, self.row))
            self.assertTrue(self.apply(False)["ok"])
            self.assertFalse(dialog.path_for(self.root, "example").exists())
            worker._complete.assert_awaited_once()

    def test_unexpected_policy_or_command_cannot_be_installed(self):
        for output in ({"search": "standalone_link"}, {"parse": "always"}, {}):
            with patch.object(dialog, "generate", AsyncMock(return_value=output)):
                with self.assertRaises(ValueError):
                    self.apply()
                self.assertFalse(dialog.path_for(self.root, "example").exists())

    def test_uninstall_while_generating(self):
        async def replace(*args):
            save(self.root, {})
            return {"parse": "standalone_link"}
        with patch.object(dialog, "generate", replace):
            with self.assertRaises(ValueError):
                self.apply()
            self.assertFalse(dialog.path_for(self.root, "example").exists())
