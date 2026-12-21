from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.external_platform.xhs_browser import (
    _extract_note_rows, search_notes_response, user_posted_response,
)
from fat_fish.external_platform.xhs_browser_interaction import (
    BrowserInteractionClient, collect_note_response, comment_post_response,
    like_note_response, mentions_response, parse_mentions_page,
)
from fat_fish.external_platform.xhs_browser_publication import BrowserPublisher, parse_posted_work


class BrowserPublicationWorksTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_posted_work_maps_private_and_public_states(self):
        bot = "a" * 24
        nid = "b" * 24
        priv = parse_posted_work(bot, {
            "id": nid,
            "display_title": "私密测试",
            "visible_time": 1797829269,
            "tab_status": 1,
            "permission_code": 1,
            "permission_msg": "仅自己可见",
            "images_list": [{"url": "https://img.example/1.png"}, {"url": "https://img.example/2.png"}],
        })
        self.assertEqual(priv.native_id, nid)
        self.assertEqual(priv.note.visibility, "private")
        self.assertEqual(priv.state, "published")
        self.assertEqual(len(priv.media_ids), 2)
        self.assertFalse(priv.public_verified)

        pub = parse_posted_work(bot, {
            "id": "c" * 24,
            "display_title": "审核中测试",
            "visible_time": 1797830044,
            "tab_status": 2,
            "permission_code": 0,
            "permission_msg": "",
            "images_list": [{"url": "https://img.example/1.png"}],
        })
        self.assertEqual(pub.note.visibility, "public")
        self.assertEqual(pub.state, "pending")

    async def test_works_filters_by_since_and_checks_authorization(self):
        bot = "a" * 24
        runtime = AsyncMock()
        runtime.run = AsyncMock(return_value={
            "data": {
                "notes": [
                    {"id": "b" * 24, "display_title": "旧笔记", "visible_time": 1000, "tab_status": 1, "permission_code": 1, "permission_msg": "仅自己可见", "images_list": []},
                    {"id": "c" * 24, "display_title": "新笔记", "visible_time": 5000, "tab_status": 1, "permission_code": 1, "permission_msg": "仅自己可见", "images_list": []},
                ]
            }
        })
        pub = BrowserPublisher(runtime, AsyncMock(return_value=True), Path("unused"), bot)
        works = await pub.works(bot, since=4950)
        self.assertEqual([w.native_id for w in works], ["c" * 24])


class BrowserInteractionTests(unittest.IsolatedAsyncioTestCase):
    def test_response_matchers_accept_edith_and_reject_untrusted_hosts(self):
        self.assertTrue(mentions_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/you/mentions?num=20", ok=True)))
        self.assertFalse(mentions_response(SimpleNamespace(url="https://evil.example/api/sns/web/v1/you/mentions", ok=True)))
        self.assertTrue(comment_post_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/comment/post", ok=True)))
        self.assertFalse(comment_post_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/comment/post", ok=False)))
        self.assertTrue(like_note_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/note/like", ok=True)))
        self.assertTrue(collect_note_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/note/collect", ok=True)))
        self.assertTrue(search_notes_response(SimpleNamespace(url="https://so.xiaohongshu.com/api/sns/web/v2/search/notes", ok=True)))
        self.assertTrue(user_posted_response(SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/user_posted", ok=True)))

    def test_extract_note_rows_dedups_and_keeps_xsec_token(self):
        n1, n2 = "a" * 24, "b" * 24
        rows = _extract_note_rows([
            {"id": n1, "xsec_token": "tok1", "note_card": {"display_title": "第一篇"}},
            {"id": n1, "xsec_token": "tok1", "note_card": {"display_title": "重复"}},
            {"id": n2, "title": "第二篇"},
            {"id": "bad"},
        ], "pc_search")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0].note, n1)
        self.assertEqual(rows[0][0].token, "tok1")
        self.assertEqual(rows[0][1], "第一篇")
        self.assertEqual(rows[1][0].note, n2)

    def test_parse_mentions_page_extracts_note_and_comment_ids(self):
        note_id, cid = "a" * 24, "b" * 24
        page = parse_mentions_page({
            "data": {
                "has_more": True,
                "strCursor": "next-1",
                "message_list": [
                    {"item_info": {"id": note_id}, "comment_info": {"id": cid}},
                    {"item_info": {}, "comment_info": {}},
                ],
            }
        })
        self.assertEqual(page.events, ((note_id, cid),))
        self.assertEqual(page.next_cursor, "next-1")

    async def test_poll_interactions_records_baseline_and_new_events(self):
        bot, note_id, c1, c2 = "a" * 24, "b" * 24, "c" * 24, "d" * 24
        with tempfile.TemporaryDirectory() as tmp:
            runtime = AsyncMock()
            runtime.run = AsyncMock(side_effect=[
                {"data": {"has_more": False, "message_list": [{"item_info": {"id": note_id}, "comment_info": {"id": c1}}]}},
                {"data": {"has_more": False, "message_list": [
                    {"item_info": {"id": note_id}, "comment_info": {"id": c2}},
                    {"item_info": {"id": note_id}, "comment_info": {"id": c1}},
                ]}},
            ])
            client = BrowserInteractionClient(runtime, AsyncMock(return_value=True), Path(tmp), bot)
            # First poll establishes baseline without replaying old notifications.
            first = await client.poll_interactions()
            self.assertEqual(first, [])
            # Second poll discovers only the new comment c2.
            second = await client.poll_interactions()
            self.assertEqual(second, [(note_id, c2)])
