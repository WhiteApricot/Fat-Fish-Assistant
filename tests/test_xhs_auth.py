from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock
import sys
import time

from fat_fish.external_platform import xhs_auth as auth


class AuthorizationTests(unittest.TestCase):
    def test_worker_diagnostics_exclude_remote_data(self):
        from fat_fish.external_platform import xhs_worker, xhs_client
        import json

        def fail(command, request, progress):
            progress("completion_unknown")
            progress("verify")
            raise auth.Unavailable("sensitive remote data")

        with patch.object(xhs_worker, "execute", side_effect=fail):
            result = xhs_worker.run({"command": "poll"})
        self.assertNotIn("sensitive", str(result))
        with patch.object(xhs_client, "interpreter", return_value=Path(__file__)), \
                patch("subprocess.run", return_value=MagicMock(stdout=json.dumps(result))), \
                self.assertRaisesRegex(auth.Unavailable, "手机已确认.*-1"):
            xhs_client._request(self.session.root, {"command": "poll"})

    def test_application_identity(self):
        request = MagicMock()
        request.headers = {"User-Agent": "Mac OS X", "Sec-CH-UA-Platform": "macOS", "Accept": "application/json"}
        with patch.object(auth.platform, "system", return_value="Linux"):
            auth.identify_application(request)
        self.assertEqual(request.headers, {"User-Agent": "Fat-Fish-Assistant/1.0 (Linux)", "Accept": "application/json"})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bot = "a" * 24
        self.session = auth.Session(Path(tmp.name), self.bot)
        self.challenge = dict(qr_id="challenge", code="test", expires=time.monotonic()+10, cookies={})
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.cookies = {"web_session": "test"}
        self.status = self.client.check_qr_status
        for p in (patch.dict(sys.modules, {"xhs_cli.qr_login": MagicMock()}),
                  patch.object(auth, "open_client", return_value=self.client),
                  patch.object(auth, "identity", return_value=self.bot)):
            p.start()
            self.addCleanup(p.stop)

    def test_binding_and_restore(self):
        self.status.return_value = dict(codeStatus=1)
        self.assertFalse(self.session.poll(self.challenge))
        self.assertFalse(self.session.path.exists())
        self.status.return_value = dict(codeStatus=2, userId=self.bot)
        self.assertTrue(self.session.poll(self.challenge))
        self.assertEqual(auth.Session(self.session.root, self.bot).read()["account"], self.bot)
        with self.assertRaises(auth.Unavailable):
            auth.Session(self.session.root, "c"*24).read()
        self.session.logout()
        with self.assertRaises(auth.Unavailable):
            self.session.read()

    def test_mismatch_and_expiry(self):
        self.status.return_value = dict(codeStatus=2, userId="b"*24)
        with self.assertRaises(auth.Unavailable):
            self.session.poll(self.challenge)
        self.client.complete_qr_login.assert_not_called()
        self.challenge["expires"] = 0
        with self.assertRaises(auth.Unavailable):
            self.session.poll(self.challenge)
        self.assertFalse(self.session.path.exists())

    def test_confirmed_identity_rechecked(self):
        self.status.return_value = dict(codeStatus=2, userId=self.bot)
        with patch.object(auth, "identity", return_value="c"*24), self.assertRaises(auth.Unavailable):
            self.session.poll(self.challenge)
        self.assertFalse(self.session.path.exists())

    def test_phone_confirmation_does_not_imply_web_session(self):
        error = RuntimeError()
        error.code = -1
        self.client.complete_qr_login.side_effect = error
        self.status.return_value = dict(codeStatus=2, userId=self.bot)
        steps = []
        with patch.object(auth, "identity", side_effect=auth.Unavailable("guest")), self.assertRaises(auth.Unavailable):
            self.session.poll(self.challenge, progress=steps.append)
        self.assertEqual(steps, ["poll", "confirmed", "complete", "completion_unknown", "verify"])
        self.assertFalse(self.session.path.exists())
        self.client.complete_qr_login.assert_called_once()
