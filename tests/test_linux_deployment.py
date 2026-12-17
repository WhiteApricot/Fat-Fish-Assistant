"""Regression coverage for the Linux installation and service boundaries."""

import logging
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fat_fish.core.local_credentials import InitialPasswordFilter, load_password
from fat_fish_management.dependencies import load, profile_fingerprint, verify_linux_core_host
from fat_fish_management.linux_run import configure_tool_budget
from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management import linux_run, run_chat


class LinuxDeploymentTest(unittest.TestCase):
    def test_candidate_build_does_not_initialize_or_activate_over_an_instance(self):
        from fat_fish_management import linux_install

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            instance = root / "instance"
            instance.mkdir()
            pointer = instance / "instance.json"
            pointer.write_bytes(b"original")
            argv = ["linux_install", "--offline", "--instance", str(instance), "--release", str(root / "next"),
                    "--venv", str(root / "venv"), "--cache", str(root / "cache"),
                    "--reuse-release", str(root / "previous")]
            with (patch.object(sys, "argv", argv),
                  patch.object(linux_install, "verify_linux_core_host"),
                  patch.object(linux_install, "build_release") as build,
                  patch.object(linux_install, "verify_release") as verify,
                  patch.object(linux_install, "install_environment") as environment,
                  patch.object(linux_install.subprocess, "run") as initialize,
                  patch("argparse.ArgumentParser.error", side_effect=SystemExit(2))):
                with self.assertRaises(SystemExit):
                    linux_install.main()
                build.assert_not_called()
                environment.assert_not_called()
                argv.append("--build-only")
                linux_install.main()
                self.assertEqual(build.call_args.kwargs["reuse"], root / "previous")
                self.assertTrue(build.call_args.kwargs["offline"])
                verify.assert_called_once_with(root / "next")
                self.assertEqual(environment.call_args.kwargs["profile"], "linux-core")
                initialize.assert_not_called()
            self.assertEqual(pointer.read_bytes(), b"original")

    def test_linux_service_launches_the_worker_with_managed_recovery(self):
        with (TemporaryDirectory() as tmp,
              patch.object(sys, "argv", ["linux_run", "--instance", tmp, "--unit", "ffa.service"]),
              patch.object(linux_run, "verify_linux_core_host"),
              patch.object(linux_run, "configure_tool_budget", return_value=Path(tmp)),
              patch.dict(os.environ),
              patch.object(os, "execv") as launch):
            linux_run.main()
        self.assertEqual(launch.call_args.args[1][-3:], ["--instance", str(Path(tmp).resolve()), "--linux-service"])

    def test_service_recovers_dead_writer_but_preserves_migration_upgrade_and_dirty_evidence(self):
        from fat_fish_management.instance import seal_release

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            instance = root / "instance"
            private = instance / "private"
            private.mkdir(parents=True)
            release = root / "release"
            gateway = release / "astrbot/astrbot/core/fat_fish_gateway.py"
            gateway.parent.mkdir(parents=True)
            gateway.write_text("from fat_fish.gateway.platform_gateway import PlatformGateway\n")
            seal_release(release)
            (instance / "instance.json").write_text(json.dumps({"release": str(release)}))
            (instance / "data").mkdir()
            (instance / "data/cmd_config.json").write_text(json.dumps({
                "dashboard": {"host": "127.0.0.1"}, "platform": [],
            }))
            (private / "instance-identity.json").write_text(json.dumps({"schema": 2, "mode": "verified"}))
            with closing(sqlite3.connect(private / "ffa-identities-v2.sqlite3")) as db:
                db.execute("CREATE TABLE fixture (id INTEGER)")
            marker = private / "RUNNING"
            marker.write_text("999999")

            def run(container, selected):
                self.assertEqual((container, selected), (instance, release))
                self.assertFalse(marker.exists())
                with self.assertRaises(RuntimeError), exclusive(instance):
                    self.fail("Worker lost lifecycle lock")

            with (patch.object(sys, "argv", ["run_chat", "--instance", str(instance), "--linux-service"]),
                  patch.dict(os.environ),
                  patch("fat_fish_management.manage.psutil.pid_exists", return_value=False),
                  patch.object(run_chat, "run_instance", side_effect=run) as worker):
                run_chat.main()
                self.assertEqual(len(list(private.glob("lifecycle-history/*/RUNNING"))), 1)
                marker.write_text("999999")
                for fence, reason in (("MIGRATED-OUT.json", "suspended"), ("upgrade-journal.json", "Interrupted")):
                    with self.subTest(fence=fence):
                        (private / fence).write_text("{}")
                        with self.assertRaisesRegex(ValueError, reason):
                            run_chat.main()
                        self.assertTrue(marker.exists())
                        (private / fence).unlink()
                with patch("fat_fish_management.manage.psutil.pid_exists", return_value=True):
                    with self.assertRaisesRegex(ValueError, "Recorded PID still exists"):
                        run_chat.main()
                    self.assertTrue(marker.exists())
                (private / "DIRTY").touch()
                (private / "bad.sqlite").write_bytes(b"not a valid database" * 80)
                with self.assertRaises(sqlite3.DatabaseError):
                    run_chat.main()
                self.assertTrue(marker.exists())
                self.assertTrue((private / "DIRTY").exists())
                worker.assert_called_once()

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
                configure_tool_budget("ffa.service", mount=mount, membership=membership)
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
