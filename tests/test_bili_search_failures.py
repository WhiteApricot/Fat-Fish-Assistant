"""Exercise the fixed search bridge with synthetic platform responses only."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fat_fish.external_platform.bili_search import search_videos


@unittest.skipUnless(shutil.which("node"), "Requires the BiliWhale Node runtime")
class SearchFailureTests(unittest.IsolatedAsyncioTestCase):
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
                calls.write_text("", encoding="utf-8")
                response = await search_videos("fixture", 2)
                self.assertEqual(response.get("error"), expected)
                self.assertEqual(response["status"], "unavailable" if expected else "empty_page")
                self.assertNotIn("private", repr(response))
                self.assertEqual(calls.read_text(encoding="utf-8").split(), ["nav", "search"] if searched else ["nav"])
