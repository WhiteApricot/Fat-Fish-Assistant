import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish.integrations.bilibili_read import probe_public_video_subtitles


class SubtitleCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_reuses_anonymous_metadata_and_never_passes_credentials(self):
        bvid = "BV11TCgz8EFb"
        target = f"https://www.bilibili.com/video/{bvid}"
        video = {"bvid": bvid, "title": "公开标题", "owner": {"name": "公开作者", "mid": 42},
                 "aid": 80, "duration": 16, "pubdate": 12000, "part_count": 1,
                 "pages": [{"page": 1, "cid": 99, "duration": 16, "part": "首分 P"}]}
        metadata = SimpleNamespace(returncode=0, stdout=json.dumps({"code": 0, "data": video}))
        listed = SimpleNamespace(returncode=0, stdout='{"status":"listed"}')
        blocked = SimpleNamespace(returncode=4, stdout="")
        malformed = SimpleNamespace(returncode=0, stdout='{"status":"listed","url":"fixture"}')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "bili.mjs"
            cli.touch()
            settings = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_PUBLIC_PROFILE_DIR": str(root / "anonymous"),
                        "FFA_BILI_WHALE_PROFILE_DIR": str(root / "bot"), "DEEPSEEK_API_KEY": "fixture"}
            with patch.dict(os.environ, settings, clear=True), patch(
                "fat_fish.integrations.bilibili_read._run_read_process", side_effect=[metadata, listed],
            ) as invoke:
                self.assertEqual(await probe_public_video_subtitles(target), "listed")
                self.assertEqual(invoke.call_args.args[0][-4:], [str(root), bvid, "99", "--catalog"])
                self.assertEqual(invoke.call_args.kwargs["env"]["HOME"], str(root / "anonymous"))
                self.assertNotIn("DEEPSEEK_API_KEY", invoke.call_args.kwargs["env"])
                invoke.side_effect = [blocked]
                self.assertEqual(await probe_public_video_subtitles(target), "blocked")
                invoke.side_effect = [metadata, blocked]
                self.assertEqual(await probe_public_video_subtitles(target), "blocked")
                invoke.side_effect = [metadata, malformed]
                self.assertEqual(await probe_public_video_subtitles(target), "unavailable")

    def test_catalog_bridge_never_downloads_a_listed_track(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node unavailable")
        bridge = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform/bili_public_video_subtitles.mjs"
        with TemporaryDirectory() as directory:
            tools = Path(directory)
            (tools / "lib").mkdir()
            (tools / "lib/traffic.mjs").write_text(
                "export function guardedFetch() { throw new Error('unexpected CDN download') }", encoding="utf-8")
            (tools / "lib/bili-api.mjs").write_text("""
export const signWbi = () => 'signed=fixture'
export async function apiGet(address) {
  if (new URL(address).pathname === '/x/web-interface/nav')
    return {code: -101, data: {isLogin: false, wbi_img: {}}}
  if (process.env.FIXTURE_CASE === 'limited') return {code: -412}
  if (process.env.FIXTURE_CASE === 'denied') return {code: -101}
  if (process.env.FIXTURE_CASE === 'unknown') return {code: -1}
  const row = {lan: 'zh-CN', subtitle_url: 'https://sample.hdslb.com/track?auth_key=fixture'}
  const subtitles = process.env.FIXTURE_CASE === 'empty' ? [] : [row]
  return {code: 0, data: {subtitle: {subtitles}}}
}
""", encoding="utf-8")
            for case, status, code in (("listed", "listed", 0), ("empty", "empty", 0),
                                       ("limited", None, 4), ("denied", None, 4), ("unknown", None, 3)):
                with self.subTest(case=case):
                    result = subprocess.run(
                        [node, str(bridge), directory, "BV11TCgz8EFb", "99", "--catalog"],
                        env={**os.environ, "FIXTURE_CASE": case}, capture_output=True, timeout=8,
                    )
                    self.assertEqual(result.returncode, code)
                    self.assertNotIn(b"auth_key", result.stdout + result.stderr)
                    if status is None:
                        self.assertEqual(result.stdout, b"")
                    else:
                        self.assertEqual(json.loads(result.stdout), {"status": status})
