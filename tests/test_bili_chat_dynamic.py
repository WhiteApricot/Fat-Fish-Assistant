import json
import unittest
from dataclasses import asdict
from unittest.mock import patch

from fat_fish.integrations import bilibili_read
from fat_fish.integrations.bili_chat_dynamic import read_dynamic_thread


class DynamicThreadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.url = "https://www.bilibili.com/opus/123"
        self.source = asdict(bilibili_read.resolve(self.url))
        self.target = {"oid": "9923451234567891234", "type": 11}
        self.root = {"id": "55", "reply_count": 2, "text": "有意思"}
        self.comments = {"authentication": "anonymous", "status": "sampled",
                         "comment_target": self.target,
                         "items": [{"id": "44", "reply_count": 3, "text": "其他"}, self.root]}
        self.dynamic = {"source": self.source, "status": "complete", "authentication": "anonymous",
                        "metadata": {"comment_target": self.target}, "comments": self.comments,
                        "text": "不应进入楼中楼"}
        self.result = {"source": self.source, "comment_target": self.target, "authentication": "anonymous",
                       "status": "sampled", "page": 1, "root": "55",
                       "items": [{"id": "56", "parent": "55", "text": "回复"}]}
        self.read_target = bilibili_read.read_target
        self.read = self.enterContext(patch.object(bilibili_read, "read_target"))
        self.thread = self.enterContext(patch.object(bilibili_read, "read_target_thread"))

    async def query(self, root="55", allowed=lambda: True):
        self.read.return_value = json.dumps(self.dynamic)
        self.thread.return_value = self.result
        return json.loads(await read_dynamic_thread(self.url + "?spm_id_from=123", root, allowed=allowed))

    async def test_public_dynamic_verified_before_use_and_no_fallback_on_account_error(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import AsyncMock

        with TemporaryDirectory() as root:
            cli = Path(root, "bili.mjs")
            cli.touch()
            env = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": root, "FFA_BILI_BOT_UID": "42"}
            item = {"id_str": "123", "visible": True, "type": "DYNAMIC_TYPE_WORD",
                    "basic": {"in_audit": False, "is_only_fans": False},
                    "modules": {"module_dynamic": {"desc": {"text": "body"}}}}
            with patch.dict("os.environ", env), patch(
                    "fat_fish.external_platform.bili_dynamic_detail.WhalePublicDynamicReader") as reader, patch(
                    "fat_fish.external_platform.bili_read_access.read_access", return_value="authenticated") as access:
                reader.return_value.read = AsyncMock()
                reader.return_value.read_authenticated = AsyncMock(return_value={"code": 0, "data": {"item": item}})
                result = json.loads(await self.read_target(self.url, public_only=True))
                self.assertEqual((result["visibility"], result["transport_authentication"]), ("public", "verified_bot"))
                item["basic"]["is_only_fans"] = True
                result = json.loads(await self.read_target(self.url, public_only=True))
                self.assertNotIn("text", result)
                access.side_effect = ValueError()
                result = json.loads(await self.read_target(self.url))
                self.assertEqual(result["status"], "unavailable")
                reader.return_value.read.assert_not_awaited()

    async def test_public_reader_requires_visibility_without_anonymous_retry(self):
        from unittest.mock import AsyncMock, Mock
        from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader

        reader = object.__new__(WhalePublicDynamicReader)
        item = {"id_str": "123", "visible": True, "modules": {},
                "basic": {"in_audit": False, "is_only_fans": False}}
        reader.read_authenticated = AsyncMock(return_value={"code": 0, "data": {"item": item}})
        reader._read_public_receipt = Mock(return_value={"anonymous": True})
        with patch("fat_fish.external_platform.bili_read_access.read_access", return_value="authenticated"), patch.dict(
                "os.environ", {"FFA_BILI_WHALE_PROFILE_DIR": "profile", "FFA_BILI_BOT_UID": "42"}):
            self.assertEqual((await reader.read("123"))["transport_authentication"], "verified_bot")
            item["basic"]["in_audit"] = True
            with self.assertRaises(ValueError):
                await reader.read("123")
            reader._read_public_receipt.assert_not_called()
            with self.assertRaises(ValueError):
                await reader.read_text_detail("123")
            reader._read_public_receipt.assert_not_called()

    async def test_logged_in_thread_retains_reply_relationship_without_raw_ids(self):
        from fat_fish.integrations.web_search import _bili_chat_evidence

        self.result.update(transport_authentication="verified_bot", visibility="public")
        self.result["items"].append({"id": "57", "parent": "56", "text": "补充"})
        answer = await self.query()
        self.assertEqual(answer["transport_authentication"], "verified_bot")
        items = _bili_chat_evidence(answer, ())["thread"]["items"]
        self.assertEqual([row["回复对象"] for row in items], ["原评论", "本页第1条回复"])
        self.assertTrue(all("parent" not in row and "id" not in row for row in items))

    async def test_exact_root_rechecked_and_body_excluded(self):
        answer = await self.query()
        self.read.assert_awaited_once_with(self.url, public_only=True, include_comments=True)
        self.thread.assert_awaited_once_with(self.url, self.target["oid"], "55", page=1, comment_type=11)
        self.assertEqual(answer["comments"]["items"], [self.root])
        self.assertEqual(answer["thread"]["items"], self.result["items"])
        self.assertNotIn("text", answer)
        self.assertNotEqual(answer["status"], "complete")

    async def test_empty_requires_a_verified_page_even_when_count_is_zero(self):
        self.target["type"] = 17
        self.root["reply_count"] = 0
        self.result.update(status="empty_page", items=[])
        self.assertEqual((await self.query())["thread"]["status"], "empty_page")
        self.thread.assert_awaited_once_with(self.url, self.target["oid"], "55", page=1, comment_type=17)
        self.result = {"status": "unavailable"}
        self.assertEqual((await self.query())["thread"]["status"], "unavailable")

    def test_missing_reply_field_cannot_prove_empty_page(self):
        raw = {"code": 0, "data": {"root": {"oid": "456", "rpid_str": "55", "type": 11}}}
        self.assertIsNone(bilibili_read.project_thread_page(raw, "456", "55", 1, comment_type=11))
        raw["data"]["replies"] = None
        page = bilibili_read.project_thread_page(raw, "456", "55", 1, comment_type=11)
        self.assertEqual(page["status"], "empty_page")

    async def test_unverified_root_target_and_block_do_not_fall_back(self):
        self.assertEqual((await self.query("77"))["thread"]["status"], "target_unverified")
        self.comments["comment_target"] = {"oid": "456", "type": 11}
        self.assertEqual((await self.query())["thread"]["status"], "target_unverified")
        self.comments["status"] = "blocked"
        self.assertEqual((await self.query())["thread"]["status"], "blocked")
        self.dynamic["authentication"] = "verified_bot"
        self.assertEqual((await self.query())["thread"]["status"], "unavailable")
        self.thread.assert_not_awaited()

    async def test_mismatched_response_never_returns_replies(self):
        for change in ({"root": "44"}, {"page": 2}, {"source": {}}, {"comment_target": {}},
                       {"authentication": "verified_bot"}, {"items": []}, {"status": "empty_page"}):
            with self.subTest(change=change), patch.dict(self.result, change):
                result = await self.query()
                self.assertEqual(result["thread"]["status"], "unavailable")
                self.assertNotIn("items", result["thread"])

    async def test_revocation_before_or_during_reads(self):
        for i in range(3):
            checks = iter([True] * i + [False])
            self.read.reset_mock()
            self.thread.reset_mock()
            with self.assertRaises(PermissionError):
                await self.query(allowed=lambda: next(checks))
            self.assertEqual(self.read.await_count, int(i >= 1))
            self.assertEqual(self.thread.await_count, int(i == 2))

    async def test_invalid_targets_cannot_issue_requests(self):
        with self.assertRaises(ValueError):
            await self.query("not-an-id")
        with self.assertRaises(ValueError):
            await read_dynamic_thread("https://www.bilibili.com/video/BV11TCgz8EFb", "55", allowed=lambda: True)
        self.read.assert_not_awaited()
