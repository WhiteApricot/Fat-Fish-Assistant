"""Verify bounded creator activity coverage and its scoped continuation."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fat_fish.external_platform.bili_creator_activity import format_creator_activity, read_creator_activity


class CreatorActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_batch_coverage_distinguishes_empty_unverified_and_unavailable(self):
        activity = {"id": "55", "type": "DYNAMIC_TYPE_WORD", "published_at": 41}
        for rows, received, examined, expected in (
            ([], 0, 0, "empty_first_batch"),
            ([], 3, 3, "no_verified_items"),
            ([activity], 8, 6, "sampled"),
            ([activity], 0, 1, "unavailable"),
        ):
            with self.subTest(expected=expected), patch(
                "fat_fish.external_platform.bili_creator_activity._read",
                return_value={"creator": "42", "rows": rows, "received": received, "examined": examined},
            ):
                result = await read_creator_activity("42", source_name="示例作者")
                self.assertEqual(result["activity_status"], expected)
                self.assertEqual(result["pagination"]["continuation"], "unverified")
                rendered = format_creator_activity(result)
                self.assertIn("https://space.bilibili.com/42", rendered)
                self.assertIn("后续分页暂不可用", rendered)
                if expected == "sampled":
                    self.assertEqual(result["pagination"]["examined"], examined)
                    self.assertTrue(result["pagination"]["sample_limited"])
                    self.assertIn("首批中还有条目未检查", rendered)
                    self.assertIn("https://www.bilibili.com/opus/55", rendered)
                else:
                    self.assertEqual(result["items"], [])
                    self.assertNotIn("需要阅读某条动态", rendered)

    @unittest.skipUnless(shutil.which("node"), "Requires BiliWhale Node runtime")
    async def test_bridge_uses_one_credential_free_request_per_page_and_stops_repeated_offsets(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        lib = root / "lib"
        lib.mkdir()
        (lib / "traffic.mjs").write_text("export const guardedFetch = (...args) => fetch(...args)", encoding="utf-8")
        (lib / "json-exact.mjs").write_text("export const exactJson = response => response.json()", encoding="utf-8")
        hook = root / "hook.mjs"
        hook.write_text(
            """let calls = 0
globalThis.fetch = (input, options) => {
  const headers = new Headers(options.headers)
  const offset = process.argv[4]
  const expected = 'https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?host_mid=42'
    + (offset ? '&offset=fixture-offset' : '')
  if (++calls !== 1 || String(input) !== expected
      || options.redirect !== 'error' || options.credentials !== 'omit' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) {
    throw Error('unexpected first batch request')
  }
  const item = (id, uid) => ({id_str:id,type:'DYNAMIC_TYPE_WORD',
    modules:{module_author:{mid:uid,name:'Fixture',pub_ts:1760000000}}})
  return Response.json({code:0,data:{has_more:true,offset:'fixture-offset',
    items:[item('11',42),item('11',42),item('12',43),...['13','14','15','16','17','18'].map(id => item(id,42))]}})
}
""",
            encoding="utf-8",
        )
        root_source = Path(__file__).resolve().parents[1]
        bridge = root_source / "src/fat_fish/external_platform/bili_creator_activity.mjs"
        result = subprocess.run(
            ["node", "--import", hook.as_uri(), str(bridge), str(root), "42"], cwd=root,
            capture_output=True, encoding="utf-8", timeout=10, check=True,
        )
        projected = json.loads(result.stdout)
        self.assertEqual([row["id"] for row in projected["rows"]], ["11", "13", "14", "15", "16", "17"])
        self.assertEqual((projected["received"], projected["examined"]), (9, 8))
        self.assertEqual(projected["next_offset"], "fixture-offset")
        continuation = subprocess.run(
            ["node", "--import", hook.as_uri(), str(bridge), str(root), "42", projected["next_offset"]],
            cwd=root, capture_output=True, encoding="utf-8", timeout=10, check=True,
        )
        self.assertNotIn("next_offset", json.loads(continuation.stdout))
        invalid = subprocess.run(
            ["node", "--import", hook.as_uri(), str(bridge), str(root), "42", "x&host_mid=43"],
            cwd=root, capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(invalid.returncode, 2)
