"""Exercise the fixed search bridge with synthetic platform responses only."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fat_fish.external_platform.bili_search import login_status, search_videos


@unittest.skipUnless(shutil.which("node"), "Requires the BiliWhale Node runtime")
class SearchFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_only_never_searches_or_echoes_account_details(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli = root / "bili.mjs"
        cli.touch()
        (root / "lib").mkdir()
        (root / ".bili-ai").mkdir()
        self.enterContext(patch.dict("os.environ", {
            "FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": str(root),
            "FFA_BILI_BOT_UID": "424242", "FFA_BILI_RUNTIME_DISABLED": "0",
        }))
        (root / "lib/cred.mjs").write_text(
            "export const loadCred=()=>({sessdata:'synthetic-profile',bili_jct:'test',buvid3:''})")
        (root / "lib/bili-api.mjs").write_text("""
import fs from 'node:fs'
export function signWbi() { throw Error('unexpected search') }
export async function apiGet(url, headers, options) {
  if(url!=='https://api.bilibili.com/x/web-interface/nav'||options.noCache!==true)
    throw Error('unexpected route')
  fs.appendFileSync(new URL('../calls.txt', import.meta.url),'nav ')
  return JSON.parse(fs.readFileSync(new URL('../nav.json', import.meta.url),'utf8'))
}
""", encoding="utf8")
        calls = root / "calls.txt"
        self.assertIn("没有可用", await login_status(lambda: True))
        (root / ".bili-ai/credentials.json").touch()
        with self.assertRaises(PermissionError):
            await login_status(lambda: False)
        self.assertFalse(calls.exists())
        for document, expected in (
            ({"code": 0, "data": {"isLogin": True, "mid": 424242}}, "已登录"),
            ({"code": 0, "data": {"isLogin": False}}, "失效"),
            ({"code": -101}, "失效"),
            ({"code": 0, "data": {"isLogin": True, "mid": 123456}}, "不一致"),
            ({"code": 0, "data": {"isLogin": True, "mid": ["424242"]}}, "无法核实"),
            ({"code": -412}, "受限"),
            ({"code": -1, "message": "private"}, "无法核实"),
        ):
            with self.subTest(expected=expected):
                calls.write_text("")
                (root / "nav.json").write_text(json.dumps(document))
                result = await login_status(lambda: True)
                self.assertIn(expected, result)
                self.assertEqual(calls.read_text(), "nav ")
                for detail in ("private", "424242", "123456", "synthetic-profile", str(root)):
                    self.assertNotIn(detail, result)

        with patch("fat_fish.external_platform.bili_search._run_read_process") as process:
            process.return_value.returncode = 0
            process.return_value.stdout = b"verified"
            allowed = iter([True, False])
            with self.assertRaises(PermissionError):
                await login_status(lambda: next(allowed))
            process.return_value.stdout = b"verified leaked"
            self.assertIn("无法核实", await login_status(lambda: True))

    async def test_typed_rejections_and_rate_limits_do_not_leak_raw_details(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli = root / "bili.mjs"
        cli.touch()
        (root / "lib").mkdir()
        (root / ".bili-ai").mkdir()
        (root / ".bili-ai/credentials.json").touch()
        (root / "lib/cred.mjs").write_text(
            "export const loadCred = () => ({sessdata:'fixture', bili_jct:'', buvid3:''})",
            encoding="utf-8",
        )
        (root / "lib/bili-api.mjs").write_text(
            """import fs from 'node:fs/promises'
export const signWbi = () => 'synthetic=1'
export async function apiGet(url, headers, options) {
  const current = new URL(url)
  const route = current.pathname.endsWith('/nav') && options?.noCache === true ? 'nav' : 'search'
  await fs.appendFile(new URL('../calls.txt', import.meta.url), route + ' ')
  if (current.origin !== 'https://api.bilibili.com' ||
      (route === 'search' && current.pathname !== '/x/web-interface/wbi/search/type')) throw Error('wrong route')
  const replies = JSON.parse(await fs.readFile(new URL('../case.json', import.meta.url), 'utf8'))
  return replies[route]
}
""",
            encoding="utf-8",
        )
        nav = {"code": 0, "data": {"isLogin": True, "mid": 42}}
        current = root / "case.json"
        calls = root / "calls.txt"
        for auth, results, expected, searched in (
            ({"code": -101}, {}, "bot_auth", False),
            ({"code": 0, "data": {"isLogin": False}}, {}, "bot_auth", False),
            ({"code": 0, "data": {"isLogin": True, "mid": 50}}, {}, "bot_mismatch", False),
            ({"code": -412}, {}, "rate_limited", False),
            ({"code": -1, "message": "账号需要人工处理登录或验证码；private"}, {}, "action_required", False),
            (nav, {"code": -352, "message": "private"}, "rate_limited", True),
            (nav, {"code": -1, "message": "HTTP 403（private）"}, "platform_rejected", True),
            (nav, {"code": -404, "message": "private"}, "platform_rejected", True),
            (nav, {"code": -1, "message": "private"}, "tool_unavailable", True),
            (nav, {"code": 0, "data": {"result": "private"}}, "tool_unavailable", True),
            (nav, {"code": 0, "data": {"numResults": 0}}, None, True),
        ):
            with self.subTest(auth=auth, results=results), patch.dict("os.environ", {
                "FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": str(root),
                "FFA_BILI_BOT_UID": "42",
            }):
                current.write_text(json.dumps({"nav": auth, "search": results}), encoding="utf-8")
                # Each synthetic case represents a separate account/session.
                (root / ".bili-ai/credentials.json").write_text(expected or "ok")
                calls.write_text("", encoding="utf-8")
                with patch("fat_fish.external_platform.bili_read_access._cached", None):
                    response = await search_videos("fixture", 2)
                self.assertEqual(response.get("error"), expected)
                self.assertEqual(response["status"], "unavailable" if expected else "empty_page")
                self.assertNotIn("private", repr(response))
                routes = ["nav", "nav", "search"] if searched else ["nav", "nav"] if expected == "bot_auth" else ["nav"]
                self.assertEqual(calls.read_text(encoding="utf-8").split(), routes)
