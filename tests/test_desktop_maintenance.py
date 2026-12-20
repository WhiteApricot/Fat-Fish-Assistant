"""Offline desktop maintenance without credentials or a live core."""
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish_management import desktop_maintenance as controls
from fat_fish_management.desktop_platforms import publish_json
from fat_fish_management.instance import seal_release
from fat_fish_management.lifecycle_lock import exclusive


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "instance"
        self.release = self.base / "stable"
        self.private = self.root / "private"
        for path in (self.private, self.root / "logs", self.root / "data/plugins", self.release / "plugins"):
            path.mkdir(parents=True)
        publish_json(self.release / "release.json", {"schema": 1, "vendor": []})
        seal_release(self.release)
        publish_json(self.root / "instance.json", {"schema": 1, "release": str(self.release)})
        publish_json(self.private / "instance-identity.json", {"schema": 2, "mode": "verified"})
        sqlite3.connect(self.private / "ffa-identities-v2.sqlite3").close()
        self.config = self.root / "data/cmd_config.json"
        self.providers = [{"id": key, "provider_type": kind, "enable": enabled, "key": ["private-secret"]}
                          for key, kind, enabled in (("chat-v1", "chat_completion", True),
                                                     ("disabled", "chat_completion", False),
                                                     ("embedding", "embedding", True))]
        publish_json(self.config, {"provider": self.providers})
        (self.root / "logs/chat.stderr.log").write_text("error private-secret " + str(self.root), encoding="utf-8")
        ffmpeg = self.base / "ffmpeg"
        ffmpeg.write_bytes(b"fixture")
        if "imageio_ffmpeg" in sys.modules:
            self.addCleanup(sys.modules.__setitem__, "imageio_ffmpeg", sys.modules["imageio_ffmpeg"])
        else:
            self.addCleanup(sys.modules.pop, "imageio_ffmpeg")
        sys.modules["imageio_ffmpeg"] = SimpleNamespace(get_ffmpeg_exe=lambda: str(ffmpeg))
        self.enterContext(patch("fat_fish_management.instance.protect_boundary"))

    def view(self):
        return controls.status(self.root)

    def change(self, action, selection=None):
        return controls.apply(self.root, action, self.view()["revision"], selection)

    def test_no_raw_logs_paths_or_keys_and_cold_changes(self):
        before = self.view()
        self.assertEqual(before["providers"], ["chat-v1"])
        self.assertIn("1 处 error", before["diagnostics"][0])
        self.assertNotIn("private-secret", json.dumps(before))
        self.assertNotIn(str(self.root), str(before))
        for key in ["../chat-v1", "disabled", "embedding", "missing"]:
            with self.assertRaises(ValueError):
                self.change("model-select", key)
        self.change("model-select", "chat-v1")
        self.assertEqual(self.view()["provider"], "chat-v1")
        with self.assertRaises(ValueError):
            controls.apply(self.root, "segments-on", before["revision"])
        self.change("segments-on")
        self.assertTrue(self.view()["segmented"])
        self.change("segments-off")
        self.assertFalse(self.view()["segmented"])
        self.assertEqual(json.loads(self.config.read_bytes())["provider"], self.providers)

    def test_conflict_and_busy_markers(self):
        with exclusive(self.root), self.assertRaises(RuntimeError):
            self.change("segments-on")
        for name in ("RUNNING", "DIRTY", "MIGRATED-OUT.json", "upgrade-journal.json"):
            (self.private / name).touch()
            self.assertFalse(self.view()["editable"])
            with self.assertRaises(ValueError):
                self.change("backup-create")
            (self.private / name).unlink()

    def test_real_snapshot_verify_and_release_guards(self):
        publish_json(self.private / "release-upgrade.json", {"name": "../other", "sha256": "a" * 64})
        self.assertFalse(self.view()["upgrade"])
        self.change("backup-create")
        point = self.view()["snapshots"][0]
        self.assertFalse(point["verified"])
        with self.assertRaises(ValueError):
            self.change("backup-verify", "../other")
        self.change("backup-verify", point["id"])
        self.assertTrue(self.view()["snapshots"][0]["verified"])
        self.assertFalse(self.view()["upgrade"])
        self.assertFalse(self.view()["rollback"])
        with self.assertRaises(ValueError):
            self.change("release-upgrade")
        payload = controls._store(self.root) / point["id"] / "payload/data/cmd_config.json"
        payload.write_text("{}")
        with self.assertRaises(ValueError):
            self.change("backup-verify", point["id"])
        self.assertFalse(self.view()["snapshots"][0]["verified"])
        self.assertEqual(json.loads(self.config.read_bytes())["provider"], self.providers)

    def test_registered_release_switch_and_rollback_with_verified_snapshots(self):
        candidate = self.base / "candidate"
        for release in (self.release, candidate):
            (release / "plugins").mkdir(exist_ok=True, parents=True)
            publish_json(release / "release.json", {"schema": 1, "vendor": [], "build": release.name})
            entry = release / "astrbot/astrbot/core/fat_fish_gateway.py"
            entry.parent.mkdir(parents=True)
            entry.write_text("from fat_fish.gateway.platform_gateway import PlatformGateway")
            source = release / "src/fat_fish/core/identity.py"
            source.parent.mkdir(parents=True)
            source.touch()
            seal_release(release)
        pointer = self.base / "installation.json"
        publish_json(pointer, {"instance": "instance", "release": self.release.name})
        publish_json(self.private / "release-upgrade.json", {"name": candidate.name,
                     "sha256": controls._hash(candidate / "payload-manifest.json")})
        for action, expected in (("release-upgrade", candidate), ("release-rollback", self.release)):
            self.assertFalse(self.view()[action.split("-")[1]])
            self.change("backup-create")
            for point in self.view()["snapshots"]:
                if not point["verified"]:
                    self.change("backup-verify", point["id"])
                    break
            self.assertTrue(self.view()[action.split("-")[1]])
            self.change(action)
            self.assertEqual(json.loads(pointer.read_bytes())["release"], expected.name)
            self.assertEqual(Path(json.loads((self.root / "instance.json").read_bytes())["release"]), expected)
