"""Validate exact subtitle part, inventory and bounded time windows offline."""
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish.integrations.bilibili_read import read_target_subtitles


@unittest.skipUnless(shutil.which("node"), "Requires the BiliWhale Node runtime")
class BilibiliSubtitleCatalogueTests(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_and_late_window_are_bound_to_the_requested_track(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli = root / "bili.mjs"
        cli.touch()
        (root / "lib").mkdir()
        (root / ".bili-ai").mkdir()
        (root / ".bili-ai/credentials.json").touch()
        (root / "lib/cred.mjs").write_text(
            "export const loadCred = () => ({sessdata:'synthetic', bili_jct:'', buvid3:''})",
            encoding="utf-8",
        )
        (root / "lib/bili-api.mjs").write_text(
            """import fs from 'node:fs/promises'
export const signWbi = ({bvid,cid}) => new URLSearchParams({bvid,cid}).toString()
export async function apiGet(url, headers, options) {
  const current = new URL(url)
  const nav = current.pathname === '/x/web-interface/nav'
  await fs.appendFile(new URL('../calls.txt', import.meta.url), nav ? 'nav ' : 'player ')
  if (current.origin !== 'https://api.bilibili.com' || !headers.cookie?.startsWith('SESSDATA=synthetic;'))
    throw Error('wrong authenticated request')
  if (nav && options?.noCache === true) return {code:0,data:{isLogin:true,mid:42}}
  if (current.pathname !== '/x/player/wbi/v2' || current.searchParams.get('cid') !== '17' ||
      current.searchParams.get('bvid') !== 'BV1FAke00000') throw Error('wrong subtitle part')
  return {code:0,data:{subtitle:{subtitles:[
    {lan:'ai-zh',subtitle_url:'//i0.hdslb.com/subtitles/private?auth_key=hidden'},
    {lan:'en-US',subtitle_url:'//i0.hdslb.com/subtitles/en'},
    {lan:'ai-zh',subtitle_url:'//i0.hdslb.com/subtitles/duplicate'},
    {lan:'bad',subtitle_url:'https://foreign.test/no'},
    {lan:'zh/CN',subtitle_url:'//i0.hdslb.com/subtitles/no'},
    {lan:'it-IT'},
    null
  ]}}}
}
""",
            encoding="utf-8",
        )
        (root / "lib/traffic.mjs").write_text(
            """import fs from 'node:fs/promises'
export async function guardedFetch(url, options) {
  await fs.appendFile(new URL('../calls.txt', import.meta.url), 'track ')
  if (url !== 'https://i0.hdslb.com/subtitles/private?auth_key=hidden' || options.redirect !== 'error' ||
      new Headers(options.headers).has('cookie')) throw Error('wrong anonymous subtitle download')
  return Response.json({body:[
    {from:5,to:6,content:'early'},
    {from:480,to:501,content:'starts outside'},
    {from:500,to:501,content:'late start'},
    {from:720,to:724,content:'late end'},
    {from:729,to:731,content:'ends outside'}
  ]})
}
""",
            encoding="utf-8",
        )
        calls = root / "calls.txt"
        target = "https://www.bilibili.com/video/BV1FAke00000"
        env = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": str(root),
               "FFA_BILI_PUBLIC_PROFILE_DIR": str(root), "FFA_BILI_BOT_UID": "42"}
        for language, window, expected in (
            ("list", {}, "tracks_listed"),
            ("ja-JP", {}, "track_unavailable"),
            ("auto", {"start_seconds": 490, "end_seconds": 730}, "partial"),
            ("ai-zh", {"start_seconds": 600, "end_seconds": 620}, "empty_window"),
        ):
            with self.subTest(language=language, window=window), patch.dict("os.environ", env):
                calls.write_text("", encoding="utf-8")
                result = await read_target_subtitles(target, part=2, cid="17", language=language, **window)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["available_languages"], ["ai-zh", "en-US"])
                self.assertFalse(result["track_list_truncated"])
                self.assertNotIn("auth_key", repr(result))
                self.assertEqual(result.get("requested_window"), window or None)
                self.assertEqual(calls.read_text().split(), ["nav", "player"] + (["track"] if window else []))
                if expected == "partial":
                    self.assertEqual(result["selected_language"], "ai-zh")
                    sample = result["subtitles"]
                    self.assertEqual([cue["text"] for cue in sample["sample"]], ["late start", "late end"])
                    self.assertEqual(sample["coverage_intervals_seconds"], [[500, 501], [720, 724]])
                    self.assertEqual(sample["covered_seconds"], 5)
                else:
                    self.assertNotIn("subtitles", result)

        with patch.dict("os.environ", env):
            for language, start, stop in (("list", 0, 1), ("ai-zh", 0, 301), ("ai-zh", True, 5),
                                          ("ai-zh", 8, 5), ("ai-zh", None, 5)):
                with self.subTest(start=start, stop=stop), self.assertRaises(ValueError):
                    await read_target_subtitles(target, part=2, cid="17", language=language,
                                                start_seconds=start, end_seconds=stop)
            fixture = {"bvid": "BV1FAke00000", "cid": "18", "language": "list", "window": None,
                       "status": "tracks_listed", "available_languages": ["ai-zh"], "track_list_truncated": False}
            with patch("fat_fish.integrations.bilibili_read._run_read_process", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(fixture),
            )):
                unbound = await read_target_subtitles(target, part=2, cid="17", language="list")
            self.assertEqual(unbound["status"], "unavailable")
            self.assertNotIn("available_languages", unbound)
