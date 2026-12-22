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
        authors = {}
        rows = _extract_note_rows([
            {"id": n1, "xsec_token": "tok1", "note_card": {"display_title": "第一篇", "user": {"nickname": "测试作者"}}},
            {"id": n1, "xsec_token": "tok1", "note_card": {"display_title": "重复"}},
            {"id": n2, "title": "第二篇"},
            {"id": "bad"},
        ], "pc_search", authors)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0].note, n1)
        self.assertEqual(rows[0][0].token, "tok1")
        self.assertEqual(rows[0][1], "第一篇")
        self.assertEqual(authors[n1], "测试作者")
        self.assertEqual(rows[1][0].note, n2)

    async def test_pages_formats_cards_with_author_and_supports_bare_next(self):
        from fat_fish.commands.xhs_help import xhs_help
        from fat_fish.external_platform.xhs_notes import Target
        from fat_fish.gateway.xhs_read import Pages
        with tempfile.TemporaryDirectory() as tmp:
            items = [(Target(f"{i:024x}", "tok", "pc_search"), f"标题{i}", ) for i in range(1, 11)]
            authors = {f"{i:024x}": f"作者{i}" for i in range(1, 11)}
            client = SimpleNamespace(
                root=Path(tmp),
                search=AsyncMock(return_value=items),
                author_name=lambda nid: authors.get(nid, ""),
            )
            msg = SimpleNamespace(conversation=SimpleNamespace(storage_key="priv:1"))
            pages = Pages(client, msg, "owner-1")
            p1 = await pages.render("search", "塔里木河")
            self.assertIn("小红书搜索第 1 页，以下是候选。", p1)
            self.assertIn("1. 标题1 · 作者1", p1)
            self.assertIn("查下一页可用 /xhs results next（或 /xhs next）。", p1)
            self.assertNotIn("标题9", p1)
            p2 = await pages.render(*pages.load(""))
            self.assertIn("小红书搜索第 2 页，以下是候选。", p2)
            self.assertIn("1. 标题9 · 作者9", p2)
            self.assertNotIn("查下一页可用 /xhs next。", p2)
        top = xhs_help()
        self.assertIn("/xhs search help", top)
        self.assertIn("/xhs chat help", top)
        sub = xhs_help("search")
        self.assertIn("/xhs next", sub)
        for text in (top, sub, xhs_help("account"), xhs_help("chat"), xhs_help("publish")):
            for banned in ("N07", "Chromium", "Playwright", "FFA_", "/api/", "等级", "受管浏览器"):
                self.assertNotIn(banned, text)

    def test_parse_mentions_page_extracts_note_and_comment_ids(self):
        from fat_fish.external_platform.xhs_browser_interaction import parse_mentions_targets
        note_id, cid = "a" * 24, "b" * 24
        page = parse_mentions_page({
            "data": {
                "has_more": True,
                "strCursor": "next-1",
                "message_list": [
                    {"item_info": {"id": note_id, "xsec_token": "tok_abc"}, "comment_info": {"id": cid}},
                    {"item_info": {}, "comment_info": {}},
                ],
            }
        })
        self.assertEqual(page.events, ((note_id, cid),))
        self.assertEqual(page.next_cursor, "next-1")
        targets = parse_mentions_targets({
            "data": {"message_list": [{"item_info": {"id": note_id, "xsec_token": "tok_abc"}}]}
        })
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].note, note_id)
        self.assertEqual(targets[0].token, "tok_abc")

    async def test_explore_valid_uses_public_read(self):
        from fat_fish.gateway.xhs_explore import _valid
        from fat_fish.tasks.xhs_explore import version
        nid, uid = "e" * 24, "f" * 24
        card = {"note_id": nid, "user": {"user_id": uid}, "title": "公开标题", "desc": "公开正文", "public_verified": True}
        digest = version(card, nid)
        called = []

        class FakeClient:
            _targets = {nid: SimpleNamespace(note=nid, token="tok")}

            async def read(self, target):
                raise AssertionError("should prefer public_read")

            async def public_read(self, target):
                called.append(target)
                return card

        ok = await _valid(FakeClient(), {"note": nid, "title": "公开标题", "digest": digest}, AsyncMock(return_value=True))
        self.assertTrue(ok)
        self.assertEqual(called, [nid])

    async def test_target_web_url_and_shared_interests_and_no_confirm_interact(self):
        from fat_fish.core.identity import Role
        from fat_fish.external_platform.xhs_notes import Target
        from fat_fish.gateway.xhs_explore import _shared_interests
        from fat_fish.gateway.xhs_interaction import handle_interaction

        nid = "a" * 24
        t = Target(nid, "tok123", "pc_search")
        self.assertEqual(t.canonical, f"https://www.xiaohongshu.com/explore/{nid}")
        self.assertIn("xsec_token=tok123", t.web_url)
        self.assertIn("xsec_source=pc_search", t.web_url)

        class FakeChatSettings:
            def external_interest_topics(self, kind, subject, *, purpose):
                return ("科技", "动画") if kind == "bot" else ("旅行",)

        gw = SimpleNamespace(chat_settings=FakeChatSettings())
        bot_t, mine_t = _shared_interests(gw, "owner-1")
        self.assertEqual(bot_t, ("科技", "动画"))
        self.assertEqual(mine_t, ("旅行",))

        with tempfile.TemporaryDirectory() as tmp:
            msg = SimpleNamespace(
                conversation=SimpleNamespace(kind=__import__("fat_fish.communication.model", fromlist=["ChatKind"]).ChatKind.PRIVATE, storage_key="priv:1"),
                sender=SimpleNamespace(subject="123"),
            )
            rt = SimpleNamespace(authorize=lambda m: SimpleNamespace(role=Role.OWNER, principal_id="owner-1"))
            client = SimpleNamespace(
                interaction_evidence=AsyncMock(),
                submit_interaction=AsyncMock(),
                interaction_receipt=AsyncMock(),
            )
            reply = await handle_interaction(gw, msg, "owner-1", "interact restricted", client, "b" * 24, Path(tmp), runtime=rt, event=None)
            self.assertEqual(reply, "小红书自主互动授权：受限模式。")
            reply_policy = await handle_interaction(gw, msg, "owner-1", "reply-policy", client, "b" * 24, Path(tmp), runtime=rt, event=None)
            self.assertIn("陌生用户每七天最多", reply_policy)
            self.assertIn("肥鱼助手用户最多", reply_policy)
            # Confirm 'reply' was auto-enabled when switching to restricted mode.
            from fat_fish.external_platform.xhs_interaction import InteractionLedger
            policy = InteractionLedger(Path(tmp) / "xhs-interaction.sqlite3", "b" * 24).policy()
            self.assertEqual(policy.mode, "restricted")
            self.assertIn("reply", policy.automatic)

    async def test_sqlite_row_explore_restricted_owner_and_malformed_subcomment(self):
        import sqlite3
        from fat_fish.external_platform.xhs_interaction import InteractionLedger
        from fat_fish.external_platform.xhs_interaction_policy import Intent, Policy
        from fat_fish.external_platform.xhs_interaction_transport import _evidence
        from fat_fish.gateway.xhs_explore import _link, _valid
        from fat_fish.tasks.xhs_explore import version
        from fat_fish.tasks.xhs_interactions import process_notifications

        nid, uid, bot, c1, c2 = "1" * 24, "2" * 24, "3" * 24, "4" * 24, "5" * 24
        card = {"note_id": nid, "user": {"user_id": uid}, "title": "科技动态", "desc": "正文", "public_verified": True}
        digest = version(card, nid)

        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE r (note TEXT, title TEXT, digest TEXT)")
        con.execute("INSERT INTO r VALUES (?,?,?)", (nid, "科技动态", digest))
        row = con.execute("SELECT * FROM r").fetchone()

        class FakeClient:
            _targets = {}
            async def resolve_missing_token(self, note, title):
                return None
            async def public_read(self, note):
                return card

        self.assertTrue(await _valid(FakeClient(), row, AsyncMock(return_value=True)))
        self.assertIn(nid, _link(row, FakeClient()))

        # Malformed sub-comment (missing target_comment user_id) is skipped safely.
        ev, _ = _evidence(bot, card, [{
            "id": c1, "note_id": nid, "content": "父评", "user_info": {"user_id": uid},
            "invalid": False, "status": 0,
            "sub_comments": [{
                "id": c2, "note_id": nid, "content": "坏子评", "user_info": {"user_id": uid},
                "invalid": False, "status": 0, "target_comment": {"id": c1, "user_info": {}},
            }],
        }])
        self.assertIn(c1, ev.detail.comments)
        self.assertNotIn(c2, ev.detail.comments)

        # Restricted mode rejects owner-authored note unless explicitly listed in authors.
        pol = Policy(mode="restricted", owners=frozenset({uid}), automatic=frozenset({"reply"}))
        intent = Intent("op1", "comment", nid, uid, pol.revision, "hi")
        self.assertFalse(pol.permits(intent, ev, manual=True))
        self.assertTrue(Policy(mode="full", automatic=frozenset({"reply"})).permits(intent, ev, manual=True))

        # Failing evidence on first notification does not block the second.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = InteractionLedger(Path(tmp) / "xhs-interaction.sqlite3", bot)
            ledger.change(Policy(mode="full", automatic=frozenset({"reply"})))
            seen_notes = []

            class PollClient:
                def interaction_ledger(self):
                    return ledger
                async def poll_interactions(self):
                    return [("a" * 24, c1), (nid, c1)]
                async def interaction_evidence(self, note, scope):
                    seen_notes.append(note)
                    if note == "a" * 24:
                        raise ValueError("malformed note")
                    return ev

            res = await process_notifications(PollClient(), AsyncMock(return_value=""), AsyncMock(return_value=True))
            self.assertEqual(res, [])
            self.assertEqual(seen_notes, ["a" * 24, nid])

    async def test_notification_boundary_recovery_and_explore_quality_and_clean_summary(self):
        from fat_fish.external_platform.xhs_browser import _parse_count
        from fat_fish.gateway.xhs_explore import _clean_summary, _compose_push_message

        self.assertEqual(_parse_count(120), 120)
        self.assertEqual(_parse_count("1.2万"), 12000)
        self.assertEqual(_parse_count("2千"), 2000)
        self.assertEqual(_parse_count("520+"), 520)
        self.assertIsNone(_parse_count(""))

        raw_deep = (
            "Codex动画教程\n"
            "这篇笔记讲的是用代码做动效，先写清目标和验收标准。\n"
            "共 8 图，尝试分析前 3 图。\n"
            "图3缺少视觉证据\n"
            "https://www.xiaohongshu.com/explore/6a9ebe41000000001203edbc"
        )
        cleaned = _clean_summary(raw_deep)
        self.assertIn("用代码做动效", cleaned)
        self.assertNotIn("共 8 图", cleaned)
        self.assertNotIn("缺少视觉证据", cleaned)
        self.assertNotIn("https://", cleaned)

        import sqlite3
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE r (title TEXT, synopsis TEXT)")
        con.execute("INSERT INTO r VALUES (?,?)", ("Codex动画教程", "结合 Remotion 用代码化方式做动画"))
        row = con.execute("SELECT * FROM r").fetchone()
        msg = await _compose_push_message(SimpleNamespace(context=None), row, "https://www.xiaohongshu.com/explore/abc?xsec_token=t", AsyncMock(return_value=True))
        self.assertIn("《Codex动画教程》", msg)
        self.assertIn("xsec_token=t", msg)
        self.assertNotIn("【系统】", msg)

        # Boundary recovery when old stream head rolled off page 1.
        bot, n1, old_head, new_c = "a" * 24, "b" * 24, "c" * 24, "d" * 24
        with tempfile.TemporaryDirectory() as tmp:
            runtime = AsyncMock()
            runtime.run = AsyncMock(return_value={
                "data": {"has_more": True, "strCursor": "cur1", "message_list": [
                    {"item_info": {"id": n1, "xsec_token": "tok1"}, "comment_info": {"id": new_c}},
                ]}
            })
            client = BrowserInteractionClient(runtime, AsyncMock(return_value=True), Path(tmp), bot)
            ledger = client.interaction_ledger()
            with ledger.transaction() as db:
                db.execute("INSERT INTO xhs_stream VALUES(?,?,?)", (bot, "mentions", old_head))
            recovered = await client.poll_interactions(include_existing=False)
            self.assertEqual(recovered, [(n1, new_c)])
            # Manual polling can seed unseen events but cannot replay acknowledged ones.
            manual = await client.poll_interactions(include_existing=True)
            self.assertEqual(manual, [(n1, new_c)])
            ledger.ack(n1, new_c)
            self.assertEqual(await client.poll_interactions(include_existing=True), [])

    async def test_own_note_public_from_other_comment_and_slash_progress_system_only(self):
        from unittest.mock import patch
        from fat_fish.integrations.web_chat import start_web_progress

        bot, other, nid, c1 = "a" * 24, "b" * 24, "c" * 24, "d" * 24
        with tempfile.TemporaryDirectory() as tmp:
            client = BrowserInteractionClient(AsyncMock(), AsyncMock(return_value=True), Path(tmp), bot)
            loaded_with_other = {
                "note_card": {"note_id": nid, "user": {"user_id": bot}, "title": "BOT笔记", "desc": "hi", "public_verified": False},
                "comments": [{"id": c1, "note_id": nid, "content": "鱼，你幸福不", "user_info": {"user_id": other}, "invalid": False, "status": 0}],
            }
            client.comments = AsyncMock(return_value=(nid, loaded_with_other))
            ev, _ = await client._snapshot(nid, comments=True)
            self.assertTrue(ev.public)

            loaded_self_only = {
                "note_card": {"note_id": nid, "user": {"user_id": bot}, "title": "BOT私密笔记", "desc": "hi", "public_verified": False},
                "comments": [{"id": c1, "note_id": nid, "content": "自评", "user_info": {"user_id": bot}, "invalid": False, "status": 0}],
            }
            client.comments = AsyncMock(return_value=(nid, loaded_self_only))
            ev2, _ = await client._snapshot(nid, comments=True)
            self.assertFalse(ev2.public)

        # Verify slash command skips persona compose and sends only 【系统】 waiting text.
        import sys, types
        sent = []
        class FakeEvent:
            def __init__(self):
                self._extras = {
                    "_ffa_platform_admission": object(),
                    "_ffa_platform_authorize": lambda: True,
                    "_ffa_reply_is_command": True,
                    "_ffa_wait_context": object(),
                    "_ffa_latest_arrival": 0.0,
                }
            def get_extra(self, k, default=None):
                return self._extras.get(k, default)
            def set_extra(self, k, v):
                self._extras[k] = v
            def is_stopped(self):
                return True
            async def send(self, msg):
                sent.append(msg)

        class FakeChain:
            def __init__(self, type=None):
                self.type = type
                self.text = ""
            def message(self, text):
                self.text = text
                return self

        fake_astr = {
            "astrbot": types.ModuleType("astrbot"),
            "astrbot.api": types.ModuleType("astrbot.api"),
            "astrbot.api.event": types.SimpleNamespace(MessageChain=FakeChain),
        }
        ev = FakeEvent()
        with patch.dict(sys.modules, fake_astr), \
                patch("fat_fish.integrations.web_chat.prepare_voice") as mock_voice:
            start_web_progress(ev, activity="xhs", system_message="正在执行小红书任务，完成后会发送结果。", allow_stopped=True)
            await ev.get_extra("_ffa_web_progress_task")
            mock_voice.assert_not_called()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].text, "【系统】正在执行小红书任务，完成后会发送结果。")

    async def test_reply_context_schema_persona_await_and_explore_push_mine_interest(self):
        import sqlite3
        from unittest.mock import patch
        from fat_fish.external_platform.bili_public_text import BiliPublicText
        from fat_fish.external_platform.xhs_interaction import InteractionLedger
        from fat_fish.external_platform.xhs_interaction_policy import Policy
        from fat_fish.external_platform.xhs_interaction_transport import _evidence
        from fat_fish.gateway.xhs_explore import _compose_push_message, _explore
        from fat_fish.tasks.xhs_explore import ExploreStore, Schedule
        from fat_fish.tasks.xhs_interactions import process_notifications

        # 1. suggest_reply accepts the context produced by process_notifications.
        bot, other, nid, c1 = "a" * 24, "b" * 24, "c" * 24, "d" * 24
        card = {"note_id": nid, "user": {"user_id": bot}, "title": "测试笔记", "desc": "正文内容在这里", "public_verified": True}
        ev, _ = _evidence(bot, card, [
            {"id": c1, "note_id": nid, "content": "鱼，你幸福不", "user_info": {"user_id": other}, "invalid": False, "status": 0},
        ])
        captured = {}
        writer = BiliPublicText()
        writer._complete_public = AsyncMock(return_value='{"reply":"挺幸福的呀！"}')
        async def fake_propose(candidate):
            captured["candidate"] = candidate
            return await writer.suggest_reply("s1", candidate, AsyncMock(return_value=True))

        with tempfile.TemporaryDirectory() as tmp:
            ledger = InteractionLedger(Path(tmp) / "xhs-interaction.sqlite3", bot)
            ledger.change(Policy(mode="full", automatic=frozenset({"reply"})))
            class PollClient:
                def interaction_ledger(self): return ledger
                async def poll_interactions(self, **kw): return [(nid, c1)]
                async def interaction_evidence(self, note, scope): return ev
                async def submit_interaction(self, intent):
                    captured["body"] = intent.body
                    return {"evidence": ev}
            await process_notifications(PollClient(), fake_propose, AsyncMock(return_value=True))
        self.assertEqual(captured["candidate"]["context"]["kind"], "dynamic")
        self.assertEqual(captured["candidate"]["context"]["coverage"], "dynamic_body")
        self.assertEqual(captured["body"], "挺幸福的呀！")

        # 2. _compose_push_message awaits public_default_voice and uses model persona intro.
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE r (title TEXT, synopsis TEXT)")
        con.execute("INSERT INTO r VALUES (?,?)", ("好笔记", "有趣的内容"))
        row = con.execute("SELECT * FROM r").fetchone()
        with patch("fat_fish.persona.persona_reply.public_default_voice", new=AsyncMock(return_value="俏皮幽默")), \
                patch("fat_fish.persona.persona_reply.request_public_text", new=AsyncMock(return_value="这篇超有意思，快来看看！")):
            msg = await _compose_push_message(SimpleNamespace(context=object()), row, "https://www.xiaohongshu.com/explore/abc?xsec_token=t", AsyncMock(return_value=True))
        self.assertTrue(msg.startswith("这篇超有意思，快来看看！"))
        self.assertIn("xsec_token=t", msg)

        # 3. _explore(prefer_mine=True) searches using mine interests (randomly chosen), not bot interests.
        searched = []
        class FakeCS:
            def external_interest_topics(self, kind, subject, *, purpose):
                return ("科技", "动画") if kind == "bot" else ("美食", "旅行")
        class FakeSearchClient:
            async def search(self, term):
                searched.append(term)
                return []
        with tempfile.TemporaryDirectory() as tmp:
            db = ExploreStore(Path(tmp), bot)
            p = Schedule("owner-1", '["qq","i","1","private","2","2"]', budget=5)
            await _explore(SimpleNamespace(chat_settings=FakeCS()), FakeSearchClient(), db, p,
                           SimpleNamespace(), AsyncMock(return_value=True), 1000, SimpleNamespace(), prefer_mine=True)
        self.assertEqual(len(searched), 1)
        self.assertIn(searched[0], ("美食", "旅行"))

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
