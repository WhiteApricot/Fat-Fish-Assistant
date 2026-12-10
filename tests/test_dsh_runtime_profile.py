import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fat_fish.external_platform import dsh_launcher
from fat_fish.external_platform.dsh_runtime_profile import PROFILE_NAME, profile_settings


class DshRuntimeProfileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = {
            "version": 1, "enabled": True, "runtime": "wsl",
            "launcher": "/opt/ffa/dsh-launcher", "sha256": "a" * 64,
            "wsl_distro": "Ubuntu", "wsl_uid": 1000, "slice_seconds": 24, "cold_seconds": 109,
        }

    def write(self, **changes):
        (self.root / PROFILE_NAME).write_text(json.dumps({**self.profile, **changes}), encoding="utf-8")

    def test_private_profile_is_explicit_and_reloads_during_new_start(self):
        self.assertEqual(profile_settings(self.root, "win32"), {})
        self.write(enabled=False)
        self.assertEqual(profile_settings(self.root, "win32"), {})
        self.write()
        options = profile_settings(self.root, "win32")
        self.assertEqual(options["FFA_DSH_WSL_UID"], "1000")
        self.assertNotIn("FFA_DSH_MODEL_API_KEY", options)
        self.write(use_instance_deepseek_key=True)
        with self.assertRaisesRegex(ValueError, "credential unavailable"):
            profile_settings(self.root, "win32")
        (self.root / "deepseek-key.txt").write_text("fixture-key-0000000", encoding="utf-8")
        self.assertEqual(profile_settings(self.root, "win32")["FFA_DSH_MODEL_API_KEY"], "fixture-key-0000000")

    def test_rejects_host_mismatch_invalid_types_and_inline_credentials(self):
        self.write()
        with self.assertRaisesRegex(ValueError, "incompatible"):
            profile_settings(self.root, "linux")
        for changes in ({"wsl_uid": "1000"}, {"key": "fixture-inline-key"}, {"version": True},
                        {"enabled": 1}, {"scoped_evidence": "false"}):
            with self.subTest(changes=changes):
                self.write(**changes)
                with self.assertRaises(ValueError):
                    profile_settings(self.root, "win32")

    def test_platform_launcher_receives_profile_and_explicit_env_takes_precedence(self):
        self.write()
        with patch.object(dsh_launcher.sys, "platform", "win32"), patch.dict(dsh_launcher.os.environ, {}, clear=True), patch(
                "fat_fish.external_platform.dsh_wsl.DshWslLauncher") as launcher:
            configured = dsh_launcher.configured_dsh(scratch_root=self.root)
            self.assertIsNotNone(configured)
            self.assertEqual(configured.model, "deepseek-flash")
            launcher.assert_called_once_with("Ubuntu", "1000", "/opt/ffa/dsh-launcher", "a" * 64,
                                             model_key=None, scratch_root=self.root, rpc_timeout=24, cold_timeout=109)
            launcher.reset_mock()
            with patch.dict(dsh_launcher.os.environ, {"FFA_DSH_WSL_DISTRO": "Override",
                            "FFA_DSH_WSL_UID": "1100", "FFA_DSH_READONLY_LAUNCHER": "/other/launcher",
                            "FFA_DSH_READONLY_LAUNCHER_SHA256": "b" * 64,
                            "FFA_DSH_MODEL": "deepseek-v4-flash"}):
                configured = dsh_launcher.configured_dsh(scratch_root=self.root)
                self.assertEqual(configured.model, "deepseek-v4-flash")
            launcher.assert_called_once_with("Override", "1100", "/other/launcher", "b" * 64,
                                             model_key=None, scratch_root=self.root, rpc_timeout=18, cold_timeout=115)

    def test_profile_file_limit(self):
        (self.root / PROFILE_NAME).write_bytes(b" " * 4097)
        with self.assertRaisesRegex(ValueError, "Invalid instance DSH runtime profile"):
            profile_settings(self.root, "win32")
