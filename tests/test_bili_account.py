import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from fat_fish_management import bili_account as account


CREDS = {"sessdata": "fake-session" * 3, "bili_jct": "a" * 32, "buvid3": "test-device"}
NAV = ({"isLogin": True, "mid": 7654321}, {})
GUEST = ({"isLogin": False}, {})
PROBES = [
    ({"list": [{"aid": 23}]}, {}),
    ({"title": "example", "aid": 23, "bvid": "BV1xx411c7mD", "pages": [{"cid": 15}]}, {}),
    ({"replies": []}, {}), ([], {}), ({"subtitle": {"subtitles": []}}, {}), ({"items": []}, {}),
    ({"follow_unread": 1}, {}), ({"result": []}, {}), ({"list": {"vlist": []}}, {}),
]
ANONYMOUS = [GUEST, *PROBES[:6], *PROBES[7:]]
CONFIRMED = ({"code": 0}, {"SESSDATA": CREDS["sessdata"], "bili_jct": CREDS["bili_jct"]})


class BiliPanelAccountTests(unittest.TestCase):
    def setUp(self):
        for mock in (patch.object(account, "_query", return_value="sample=true"), patch.object(account.time, "sleep")):
            mock.start()
            self.addCleanup(mock.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.instance = Path(temp.name).resolve()
        private = self.instance / "private"
        private.mkdir()
        self.settings = private / "ffa-bilibili-runtime.json"
        cli = self.instance / "bili.mjs"
        cli.touch()
        self.env = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": str(private),
                    "FFA_BILI_BOT_UID": "7654321", "FFA_BILI_ENABLE_COMMENT_PUBLICATION": "1"}
        self.settings.write_text(json.dumps(self.env))
        self.file = private / ".bili-ai" / "credentials.json"
        self.file.parent.mkdir()
        self.challenge = {"tag": account._binding(self.instance)[2], "key": "hidden-key", "device": CREDS["buvid3"],
                          "expiresAt": int(time.time() * 1000) + 100000}

    def call(self, action, **kwargs):
        return account.run(self.instance, {"action": action, **kwargs})

    def test_local_status_cli_and_disabled_service(self):
        self.file.write_text(json.dumps(CREDS))
        self.settings.write_text(json.dumps({**self.env, "FFA_BILI_RUNTIME_DISABLED": "1"}))
        with patch.object(account, "_request") as network:
            data = self.call("status")
            self.assertEqual(data["login"], "unchecked")
            self.assertIsNone(data["checkedAt"])
            self.assertTrue(all(c["status"] == "disabled" for c in data["capabilities"]))
            network.assert_not_called()
        (self.settings.parent / "instance-identity.json").write_text('{"schema":2,"mode":"verified"}')
        (self.settings.parent / "ffa-identities-v2.sqlite3").touch()
        out = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8",
                              str(Path(account.__file__).with_name("desktop_controls.py")),
                              "bili-account", "--instance", str(self.instance)],
                             input='{"action":"status"}', text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(out.stdout), data)
        self.assertNotIn(CREDS["sessdata"], out.stdout)

    def test_anonymous_only_without_credentials(self):
        with patch.object(account, "_request", side_effect=ANONYMOUS) as network:
            data = self.call("check")
            self.assertEqual(data["login"], "signed_out")
            self.assertEqual(network.call_count, len(ANONYMOUS))
            self.assertTrue(all("single_unread" not in c.args[0] for c in network.call_args_list))
            self.assertTrue(all(c.args[1] is None for c in network.call_args_list))
        self.file.write_text(json.dumps({**CREDS, "sessdata": "bad\r\ncookie"}))
        with patch.object(account, "_request") as network:
            self.assertEqual(self.call("check")["login"], "error")
            network.assert_not_called()

    def test_strict_mode_reports_only_diagnostic_access_while_signed_out(self):
        self.settings.write_text(json.dumps({**self.env, "FFA_BILI_REQUIRE_AUTHENTICATED": "1"}))
        with patch.object(account, "_request", side_effect=ANONYMOUS):
            data = self.call("check")
        self.assertTrue(all(c["status"] == "disabled" and "匿名" in c["detail"] for c in data["capabilities"][:3]))

    def test_signed_reads_and_bound_cache_without_sensitive_fields(self):
        self.file.write_text(json.dumps(CREDS))
        with patch.object(account, "_request", side_effect=[NAV, *PROBES]) as network:
            data = self.call("check")
            self.assertEqual(network.call_count, 10)
            self.assertEqual(len([c for c in data["capabilities"] if c["kind"] == "probe"]), 10)
            self.assertTrue(all(c["status"] == "available" for c in data["capabilities"][:10]))
            self.assertTrue(all(c["kind"] == "setting" for c in data["capabilities"][10:]))
            self.assertNotIn("follow_unread", json.dumps(data))
            self.assertTrue(all(c.args[1] == CREDS for c in network.call_args_list))
            self.assertTrue(all(c["status"] == "available" for c in data["capabilities"][:3]))
            self.assertNotIn("fake-session", json.dumps(data))
            self.assertNotIn("7654321", json.dumps(data))
            self.assertEqual(self.call("status")["login"], "verified")
            self.file.unlink()
            self.assertEqual(self.call("status")["login"], "signed_out")

    def test_invalid_and_throttled_do_not_fallback_or_continue(self):
        self.file.write_text(json.dumps(CREDS))
        for nav, expected in [(({"isLogin": False}, {}), "expired"),
                              (({"isLogin": True, "mid": 1}, {}), "mismatch"),
                              (account.CheckFailed("limited"), "limited")]:
            with patch.object(account, "_request", side_effect=[nav]) as network:
                self.assertEqual(self.call("check")["login"], expected)
                network.assert_called_once()
        with patch.object(account, "_request", side_effect=[NAV, PROBES[0], account.CheckFailed("limited"), PROBES[2], *PROBES[5:]]) as network:
            data = self.call("check")
            self.assertEqual(network.call_count, 8)
            self.assertEqual([c["status"] for c in data["capabilities"][:3]], ["available", "limited", "unknown"])

    def test_412_reports_exact_probe_and_continues_later_checks(self):
        self.file.write_text(json.dumps(CREDS))
        with patch.object(account, "_request", side_effect=[NAV, *PROBES[:5], account.CheckFailed("limited", "HTTP 412"), *PROBES[6:]]) as network:
            data = self.call("check")
            self.assertEqual(network.call_count, 10)
            rows = data["capabilities"]
            self.assertEqual(rows[6]["status"], "limited")
            self.assertIn("412", rows[6]["detail"])
            self.assertTrue(all(row["status"] == "available" for row in rows[7:10]))

    def test_non_rate_failure_does_not_hide_independent_probes(self):
        self.file.write_text(json.dumps(CREDS))
        with patch.object(account, "_request", side_effect=[NAV, account.CheckFailed(), *PROBES[5:]]):
            rows = self.call("check")["capabilities"]
        self.assertEqual(rows[0]["status"], "error")
        self.assertTrue(all(c["status"] == "unknown" for c in rows[1:6]))
        self.assertTrue(all(c["status"] == "available" for c in rows[6:10]))

    def test_expiry_mid_check_stops_without_switching_to_anonymous(self):
        self.file.write_text(json.dumps(CREDS))
        with patch.object(account, "_request", side_effect=[NAV, *PROBES[:3], account.CheckFailed("expired")]) as network:
            data = self.call("check")
            self.assertEqual(network.call_count, 5)
            self.assertTrue(all(c.args[1] == CREDS for c in network.call_args_list))
            self.assertEqual(data["login"], "expired")
            self.assertIn("登录已失效", data["capabilities"][5]["detail"])

    def test_shared_cache_and_sliding_quota_never_store_session_or_user_identity(self):
        self.file.write_text(json.dumps(CREDS))
        clock = 1_800_000_000
        with patch.object(account.time, "time", return_value=clock) as now, patch.object(
            account, "_request", side_effect=[NAV, *PROBES] * 8
        ) as network:
            self.call("refresh")
            self.call("refresh")
            self.assertEqual(network.call_count, 10)
            for _ in range(5):
                self.assertTrue(self.call("check", _principal="manager:opaque")["ok"])
            now.return_value += 299
            self.assertEqual(self.call("check", _principal="manager:opaque")["reason"], "quota")
            self.assertTrue(self.call("check", _principal="owner")["ok"])
            now.return_value += 1
            self.assertTrue(self.call("check", _principal="manager:opaque")["ok"])
            self.assertEqual(network.call_count, 80)
            cache = (self.settings.parent / "bili-health.json").read_text(encoding="utf8")
            for secret in ("fake-session", "opaque", "7654321", "SESSDATA", "example", "fake-key"):
                self.assertNotIn(secret, cache)
            self.assertEqual(self.call("status")["login"], "verified")

    def test_hourly_refresh_skip_disabled_and_concurrent_workers(self):
        self.file.write_text(json.dumps(CREDS))
        with patch.object(account.time, "time", return_value=1_800_000_000) as now, patch.object(
            account, "_request", side_effect=[NAV, *PROBES] * 2
        ) as network:
            self.call("refresh")
            now.return_value += 3599
            self.call("refresh")
            self.assertEqual(network.call_count, 10)
            now.return_value += 1
            with account.exclusive(self.instance, ".bili-check-lock"):
                self.assertEqual(self.call("refresh")["reason"], "busy")
                self.assertEqual(self.call("status")["login"], "verified")
            self.call("refresh")
            self.assertEqual(network.call_count, 20)
            self.settings.write_text(json.dumps({**self.env, "FFA_BILI_RUNTIME_DISABLED": "1"}))
            now.return_value += 3601
            self.call("refresh")
            self.assertEqual(network.call_count, 20)

    def test_cookie_transport_and_412(self):
        with patch.object(account, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError("https://test.invalid", 412, "", {}, None)
            with self.assertRaises(account.CheckFailed) as exc:
                account._request(account.API + "/x/web-interface/nav", CREDS)
            self.assertEqual(exc.exception.kind, "limited")
            req = opener.return_value.open.call_args.args[0]
            self.assertIn(CREDS["sessdata"], req.get_header("Cookie"))
            self.assertIsNone(opener.call_args.args[0].redirect_request(None))

    def test_qr_is_png_and_only_official_url_is_rendered(self):
        device = ({"b_3": CREDS["buvid3"]}, {})
        qr = {"url": "https://passport.bilibili.com/login?code=x", "qrcode_key": "fake-key"}
        with patch.object(account, "_request", side_effect=[device, ({**qr, "url": "https://attacker.test"}, {})]):
            with patch.dict(sys.modules, {"qrcode": Mock()}):
                self.assertEqual(self.call("qr")["qr"]["state"], "error")
        try:
            import qrcode  # noqa: F401
        except ImportError:
            self.skipTest("QR rendering requires managed core dependencies")
        with patch.object(account, "_request", side_effect=[device, (qr, {})]):
            data = self.call("qr")
            self.assertEqual(data["qr"]["state"], "waiting")
            self.assertTrue(base64.b64decode(data["qr"]["image"].split(",")[1]).startswith(b"\x89PNG"))

    def test_poll_states_and_credential_write(self):
        with patch.object(account, "_request", side_effect=[({"code": 86101}, {}), ({"code": 86090}, {}),
                                                            CONFIRMED, NAV]):
            for state in ("waiting", "scanned", "verified"):
                data = self.call("poll", _challenge=self.challenge)
                self.assertEqual(data["qr"]["state"], state)
                self.assertNotIn("fake-session", json.dumps(data))
        self.assertEqual(json.loads(self.file.read_bytes()), CREDS)
        if os.name != "nt":
            self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        with patch.object(account, "_request") as network:
            self.assertEqual(self.call("poll", _challenge=self.challenge)["qr"]["state"], "expired")
            network.assert_not_called()

    def test_pending_drafts_wrong_account_and_external_change_preserve_old_credentials(self):
        self.file.write_text(json.dumps(CREDS))
        self.challenge["tag"] = account._binding(self.instance)[2]
        for response, state in [([CONFIRMED, ({"isLogin": True, "mid": 131}, {})], "mismatch"),
                                ([({"code": 86038}, {})], "expired")]:
            with patch.object(account, "_request", side_effect=response):
                self.assertEqual(self.call("poll", _challenge=self.challenge)["qr"]["state"], state)
                self.assertEqual(json.loads(self.file.read_bytes()), CREDS)
        self.file.with_name("pending-replies.json").write_text('{"items":[{}]}')
        with patch.object(account, "_request", side_effect=[CONFIRMED, NAV, account.CheckFailed("expired")]):
            self.assertEqual(self.call("poll", _challenge=self.challenge)["qr"]["state"], "error")
        self.file.write_text('{"externally-changed": true}')
        with patch.object(account, "_request") as network:
            self.assertEqual(self.call("poll", _challenge=self.challenge)["qr"]["state"], "expired")
            network.assert_not_called()
            self.assertEqual(json.loads(self.file.read_bytes()), {"externally-changed": True})


if __name__ == "__main__":
    unittest.main()
