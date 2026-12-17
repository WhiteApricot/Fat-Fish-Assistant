"""Offline video bridge tests with a fake account and a network-free fetch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fat_fish.integrations.bilibili_read import video_read_environment


class VideoAccessTests(unittest.TestCase):
    def test_selected_profile_only_and_no_downgrade(self):
        with TemporaryDirectory() as home, patch.dict(os.environ, {
                "FFA_BILI_BOT_UID": "42", "FFA_BILI_WHALE_PROFILE_DIR": home}, clear=True):
            with patch("fat_fish.external_platform.bili_read_access.read_access", return_value="authenticated"):
                env = video_read_environment("unused")
                self.assertEqual((env["HOME"], env["FFA_VIDEO_READER_UID"]), (home, "42"))
            with patch("fat_fish.external_platform.bili_read_access.read_access", side_effect=ValueError):
                with self.assertRaises(ValueError):
                    video_read_environment("unused")

    def test_public_scope_uses_login_and_redacts_before_projecting(self):
        from types import SimpleNamespace
        from fat_fish.integrations import bilibili_read as reader

        ref = reader.resolve("https://www.bilibili.com/video/BV1xx411c7mD")
        part = {"number": 1, "cid": "22", "duration_seconds": 10}
        body = [{"from": i, "to": i + 1, "content": "text"} for i in range(10)]
        body[4]["content"] = "private detail"
        payload = dict(bvid=ref.native_id, cid="22", language="zh", body=body,
                       transport_authentication="verified_bot")
        with TemporaryDirectory() as root:
            cli = Path(root) / "bili.mjs"
            cli.touch()
            with (patch.dict(os.environ, {"FFA_BILI_WHALE_CLI": str(cli)}),
                  patch("fat_fish.integrations.bili_chat_card.sensitive_information",
                        side_effect=lambda value: value == "private detail"),
                  patch.object(reader, "_read_public_video_track",
                               return_value=SimpleNamespace(stdout=json.dumps(payload).encode(), returncode=0)) as run):
                result = reader.read_public_video_part(ref, part, extended=True)
                run.assert_called_once()
                self.assertEqual(result["transport_authentication"], "verified_bot")
                self.assertEqual(result["subtitle_read"], "complete")
                self.assertNotIn("private detail", result["text"])

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_logged_video_access_keeps_cdn_credential_free(self):
        with TemporaryDirectory() as temp:
            tools = Path(temp)
            lib = tools / "lib"
            lib.mkdir()
            (lib / "cred.mjs").write_text("""
export const loadCred = () => ({sessdata:'a'.repeat(21), bili_jct:'b'})
export const looksLikeJct = () => true
""")
            (lib / "msgfeed.mjs").write_text("export const makeHeaders = () => ({ Cookie: 'fixture=1' })")
            (lib / "json-exact.mjs").write_text("export const exactJson = r => r.json()")
            (lib / "traffic.mjs").write_text("export const guardedFetch = (...args) => globalThis.fetch(...args)")
            (lib / "bili-api.mjs").write_text("""
export const apiGet = async url => (await globalThis.fetch(url.replace('/view?', '/wbi/view?')
  .replace('bvid=BV1xx411c7mD', 'bvid=BV1xx411c7mD&wts=12&w_rid=' + 'a'.repeat(32)))).json()
export const signWbi = () => 'fixture=1'
""")
            setup = tools / "setup.mjs"
            setup.write_text("""
globalThis.fetch = async (url, options) => {
  const parsed = new URL(url)
  const cdn = parsed.hostname.endsWith('.hdslb.com')
  const cookie = new Headers(options?.headers).get('cookie')
  if (cookie !== (cdn ? null : 'fixture=1')) throw Error('Credential scope')
  if (cdn) return Response.json({body:[{from:0,to:1,content:'sample'}]})
  if (parsed.pathname.endsWith('/nav'))
    return Response.json({code:0,data:{isLogin:true,mid:42,wbi_img:{}}})
  if (parsed.pathname.endsWith('/view'))
    return Response.json({code:0,data:{bvid:'BV1xx411c7mD',pages:[{cid:22}],
      state:0,rights:{pay:Number(process.env.PAY)}}})
  if (parsed.pathname.endsWith('/v2'))
    return Response.json({code:0,data:{subtitle:{subtitles:[
      {lan:'zh',subtitle_url:'https://i0.hdslb.com/a.json'}]}}})
  throw Error('unexpected route')
}
""")
            base = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform"
            for bridge, options in (("metadata", []), ("subtitles", ["22"])):
                for uid, pay in (("42", "0"), ("99", "0"), ("42", "1")):
                    with self.subTest(bridge=bridge, uid=uid, pay=pay):
                        result = subprocess.run(["node", "--import", setup.as_uri(),
                                                 str(base / f"bili_public_video_{bridge}.mjs"),
                                                 temp, "BV1xx411c7mD", *options],
                                                env={**os.environ, "FFA_VIDEO_READER_UID": uid, "PAY": pay},
                                                capture_output=True, timeout=10)
                        if uid == "42" and pay == "0":
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(json.loads(result.stdout)["transport_authentication"], "verified_bot")
                            self.assertNotIn(b"fixture", result.stdout)
                        else:
                            self.assertEqual(result.returncode, 4)
                            self.assertEqual(result.stdout, b"")
