"""Safety boundary of the optional Linux ACME socket."""
import sys
import unittest


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux certificate helper")
class PanelCertTests(unittest.TestCase):
    def test_fixed_commands_and_validated_hosts(self):
        from Linux.panel_cert import command, lineage

        for host in ["localhost", "127.0.0.1", "10.0.0.1", "0.0.0.0", "::1", "--help",
                     "not a host", "test.org/../../", "test.org:1234", "a.example;id"]:
            with self.assertRaises(ValueError):
                command(host, "issue")
        self.assertEqual(command("panel.example.org", "issue")[-2:], ["-d", "panel.example.org"])
        ip = "1.1.1.1"
        self.assertEqual(command(ip, "issue")[-4:], ["--preferred-profile", "shortlived", "--ip-address", ip])
        self.assertIn("--dry-run", command(ip, "dry-run"))
        self.assertNotIn("--force-renewal", command(ip, "renew"))
        self.assertIn(lineage(ip), command(ip, "timer"))
        with self.assertRaises(ValueError):
            command(ip, "exec")

    def test_approval_and_target_binding(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from Linux import panel_cert as cert

        with tempfile.TemporaryDirectory() as tmp, patch.object(cert, "STATE", Path(tmp)):
            with self.assertRaises(ValueError):
                cert.execute({"action":"issue","host":"panel.example.org"})
            with self.assertRaises(ValueError):
                cert.execute({"action":"renew","host":"panel.example.org"})
            self.assertEqual(cert.execute({"action":"timer"}), "idle")
