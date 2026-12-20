"""Exercise account selection and request scoping without network access."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish.external_platform import bili_read_access as access
from fat_fish.external_platform.bili_search import search_videos


class DiscoveryAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cli = self.root / "bili.mjs"
        self.cli.touch()
        self.profile = self.root / "account"
        self.credentials = self.profile / ".bili-ai" / "credentials.json"
        self.credentials.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "FFA_BILI_WHALE_CLI": str(self.cli), "FFA_BILI_WHALE_PROFILE_DIR": str(self.profile),
            "FFA_BILI_RUNTIME_DISABLED": "0", "FFA_BILI_BOT_UID": "42",
            "FFA_BILI_PUBLIC_PROFILE_DIR": str(self.root / "public"),
        }))
        self.enterContext(patch.object(access, "_cached", None))

    def test_required_login_rejects_missing_invalid_and_cached_logout(self):
        from fat_fish.integrations.bilibili_read import video_read_environment

        with patch("fat_fish.integrations.bilibili_read._run_read_process") as run:
            with patch.dict(os.environ, FFA_BILI_REQUIRE_AUTHENTICATED="1"):
                with self.assertRaises(access.VerificationError):
                    access.discovery_environment(self.root)
                run.assert_not_called()
                self.credentials.touch()
                run.return_value = SimpleNamespace(returncode=0, stdout=b"bot_auth")
                with self.assertRaises(access.VerificationError) as failed:
                    video_read_environment(self.root)
                self.assertEqual(failed.exception.code, "bot_auth")
                with self.assertRaises(access.VerificationError):
                    access.read_access()
                run.assert_called_once()
                self.assertFalse((self.root / "public").exists())
                self.credentials.write_text("changed")
                run.return_value.stdout = b"verified"
                self.assertEqual(access.read_access(), "authenticated")

    def test_only_missing_or_confirmed_logout_can_select_public_transport(self):
        with patch("fat_fish.integrations.bilibili_read._run_read_process") as run:
            self.assertEqual(access.read_access(), "anonymous")
            run.assert_not_called()
            self.credentials.touch()
            run.return_value = SimpleNamespace(returncode=0, stdout=b"verified")
            authenticated = access.discovery_environment(self.root)
            self.assertEqual(authenticated["HOME"], str(self.profile))
            self.assertEqual(authenticated["FFA_DISCOVERY_READER_UID"], "42")
            self.assertEqual(access.read_access(), "authenticated")
            run.assert_called_once()
            self.credentials.write_text("changed")
            run.return_value.stdout = b"bot_auth"
            public = access.discovery_environment(self.root)
            self.assertNotIn("FFA_DISCOVERY_READER_UID", public)
            self.assertEqual(public["HOME"], str(self.root / "public"))
            self.credentials.unlink()
            self.assertEqual(access.read_access(), "anonymous")

    def test_verification_failure_does_not_downgrade_or_expose_the_response(self):
        self.credentials.touch()
        with patch("fat_fish.integrations.bilibili_read._run_read_process") as run:
            for response in (b"rate_limited", b"bot_mismatch", b"action_required", b"unknown-secret", b"verified extra"):
                run.return_value = SimpleNamespace(returncode=0, stdout=response)
                with self.assertRaises(access.VerificationError) as caught:
                    access.discovery_environment(self.root)
                self.assertNotIn(response.decode(), str(caught.exception))
            run.side_effect = subprocess.TimeoutExpired("fixture", 1)
            with self.assertRaises(access.VerificationError):
                access.read_access()
            def replace(*args, **kwargs):
                self.credentials.write_text("new session")
                return SimpleNamespace(returncode=0, stdout=b"verified")
            run.side_effect = replace
            with self.assertRaises(access.VerificationError):
                access.read_access()

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    async def test_logged_out_search_never_loads_credentials(self):
        lib = self.root / "lib"
        lib.mkdir()
        (lib / "cred.mjs").write_text("throw Error('anonymous profile accessed')")
        (lib / "bili-api.mjs").write_text("""
export const signWbi = () => 'query=fixture'
export async function apiGet(url, headers) {
  if (new Headers(headers).has('cookie')) throw Error('cookie on anonymous transport')
  if (url.endsWith('/nav')) return {code:-101, data:{isLogin:false, wbi_img:{}}}
  return {code:0, data:{result:[{type:'video', bvid:'BV1xx411c7mD', title:'fixture'}]}}
}
""")
        result = await search_videos("fixture")
        self.assertEqual(result["status"], "candidates")
        self.credentials.touch()
        result = await search_videos("fixture")
        self.assertEqual(result["error"], "tool_unavailable")

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_verified_discovery_bridges_pin_account_and_deny_redirects(self):
        lib = self.root / "lib"
        lib.mkdir()
        (lib / "cred.mjs").write_text("""
export const loadCred = () => ({sessdata:'a'.repeat(21), bili_jct:'b'})
export const looksLikeJct = () => true
""")
        (lib / "msgfeed.mjs").write_text("export const makeHeaders = () => ({ Cookie: 'fixture=1' })")
        (lib / "json-exact.mjs").write_text("export const exactJson = r => r.json()")
        (lib / "traffic.mjs").write_text("export const guardedFetch = (...args) => globalThis.fetch(...args)")
        hook = self.root / "fixture.mjs"
        hook.write_text("""
globalThis.fetch = async (url, options) => {
  const route = new URL(url)
  if (route.origin !== 'https://api.bilibili.com' || options.redirect !== 'error' ||
      new Headers(options.headers).get('cookie') !== 'fixture=1') throw Error('unverified request')
  if (route.pathname === '/x/web-interface/nav') return Response.json({code:0, data:{isLogin:true, mid:42}})
  if (route.pathname === '/x/polymer/web-dynamic/v1/feed/space' && route.search === '?host_mid=17')
    return Response.json({code:0, data:{items:[], has_more:false}})
  if (route.pathname === '/x/web-interface/archive/related' && route.search === '?bvid=BV1xx411c7mD')
    return Response.json({code:0, data:[]})
  throw Error('unexpected route')
}
""")
        for name, target in (("creator_activity", "17"), ("related_videos", "BV1xx411c7mD")):
            bridge = Path(access.__file__).with_name(f"bili_{name}.mjs")
            for uid in ("42", "43"):
                env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}}
                result = subprocess.run(["node", "--import", hook.as_uri(), str(bridge), str(self.root), target],
                                        capture_output=True, timeout=10, env=dict(env, FFA_DISCOVERY_READER_UID=uid))
                if uid == "42":
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(json.loads(result.stdout)["rows"], [])
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout)
                self.assertNotIn(b"fixture=1", result.stdout + result.stderr)
