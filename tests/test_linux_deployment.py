"""Regression coverage for the Linux installation and service boundaries."""

import logging
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fat_fish.core.local_credentials import InitialPasswordFilter, load_password
from fat_fish_management.dependencies import load, profile_fingerprint, verify_linux_core_host
from fat_fish_management.linux_run import configure_tool_budget


class LinuxDeploymentTest(unittest.TestCase):
    def test_linux_lock_keeps_core_versions_and_replaces_only_native_artifacts(self):
        core = {row["name"]: row for row in load("core.json")}
        linux = {row["name"]: row for row in load("linux-core.json")}
        self.assertEqual(core.keys() - linux.keys(), {"pywin32", "win32_setctime"})
        self.assertEqual(linux.keys() - core.keys(), set())
        self.assertNotEqual(profile_fingerprint("linux-core"), profile_fingerprint("core"))
        for name, row in linux.items():
            with self.subTest(name=name):
                self.assertEqual(row["version"], core[name]["version"])
                self.assertNotIn("-win_", row["file"])
                if "-win_" in core[name]["file"]:
                    self.assertNotEqual(row["sha256"], core[name]["sha256"])
                else:
                    self.assertEqual(row, core[name])

    def test_linux_rejects_core_python_with_old_sqlite(self):
        with (patch("fat_fish_management.dependencies.sys.platform", "linux"),
              patch("platform.machine", return_value="x86_64"),
              patch("fat_fish_management.dependencies.sys.version_info", (3, 12, 3)),
              patch("fat_fish_management.dependencies.os.confstr", return_value="glibc 2.39", create=True),
              patch.object(sqlite3, "sqlite_version_info", (3, 45, 1))):
            with self.assertRaisesRegex(ValueError, "SQLite 3.51.3"):
                verify_linux_core_host()

    def test_unrelated_cgroup_is_never_reconfigured(self):
        with TemporaryDirectory() as tmp:
            mount = Path(tmp).resolve()
            root = mount / "system.slice" / "unrelated.service"
            (root / "ffa-host").mkdir(parents=True)
            control = root / "cgroup.subtree_control"
            control.write_text("unchanged")
            membership = mount / "membership"
            membership.write_text("0::/system.slice/unrelated.service/ffa-host\n")
            with self.assertRaises(PermissionError):
                configure_tool_budget("ffa-n02.service", mount=mount, membership=membership)
            self.assertEqual(control.read_text(), "unchanged")
            self.assertFalse((root / "ffa-tools").exists())


    @unittest.skipUnless(sys.platform.startswith("linux"), "uses Linux permission modes")
    def test_linux_dashboard_password_is_private_and_redacted(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = root / "private"
            private.mkdir()
            password = "fixture-password"
            record = logging.LogRecord("astrbot", logging.INFO, "", 0,
                                       "Initial password: %s", (password,), None)
            self.assertTrue(InitialPasswordFilter(root).filter(record))
            credential = private / "dashboard-credential.json"
            self.assertEqual(credential.stat().st_mode & 0o777, 0o600)
            self.assertEqual(load_password(root), password)
            self.assertNotIn(password, record.getMessage())
            credential.chmod(0o644)
            with self.assertRaises(PermissionError):
                load_password(root)
            credential.unlink()
            credential.symlink_to(root / "missing")
            with self.assertRaises(OSError):
                load_password(root)
