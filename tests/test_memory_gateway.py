"""Contract tests for the AstrBot boundary; runtime/model integration is tested separately."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.memory.gateway_runtime import GatewayMemory
from fat_fish.memory.runtime import Evidence


class Event:
    def __init__(self, message):
        self.extras = {
            "_ffa_message_event": message,
            "_ffa_platform_admission": SimpleNamespace(principal_id="principal", room_moderator=False),
            "_ffa_platform_authorize": lambda: True,
        }

    def get_extra(self, name, default=None):
        return self.extras.get(name, default)

    def set_extra(self, name, value):
        self.extras[name] = value


class Runtime:
    def __init__(self):
        self.events = []
        self.active = True

    async def enabled(self, scope):
        return scope.kind == "private"

    async def submit(self, event):
        self.events.append(event)

    async def recall(self, text, scopes, **grants):
        return [Evidence("point", "用户喜欢桂花茶", "source", "chat", 12, True, scopes[0].namespace, 0)]

    async def evidence_active(self, evidence):
        return self.active


class GatewayMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = GatewayMemory(SimpleNamespace(path=Path("unused")))
        self.bridge.runtime = Runtime()

    def event(self, text, *, platform="qq", group=False, reply_to=None):
        provider = ProviderId(platform, "test")
        room = Conversation(provider, "bot", ChatKind.GROUP if group else ChatKind.PRIVATE,
                            "room" if group else "person", "thread")
        return Event(MessageEvent(room, Account(provider, "person"), "id", 12, text, reply_to=reply_to))

    async def test_account_read_shares_only_bot_summary_without_user_grant_or_public_actions(self):
        from unittest.mock import AsyncMock
        from fat_fish.core.identity import Role

        runtime = self.bridge.runtime
        runtime.enabled = AsyncMock(return_value=True)
        runtime.submit = AsyncMock(return_value="accepted")
        runtime.set_grant = AsyncMock()
        self.bridge.requested_card = AsyncMock()
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        for platform in ("qq", "lark"):
            for role, group, summary, verified in (
                    (Role.MEMBER, False, "摘要", True), (Role.OWNER, True, "摘要", True),
                    (Role.OWNER, False, None, True), (Role.OWNER, False, "摘要", False),
                    (Role.OWNER, False, "摘要", True)):
                event = self.event("阅读", platform=platform, group=group)
                event.get_extra("_ffa_platform_admission").role = role
                runtime.submit.reset_mock()
                await self.bridge.read_completed(event, url, "标题", summary, (), lambda: verified,
                                                 private_only=True)
                if role == Role.OWNER and not group and summary and verified:
                    runtime.submit.assert_awaited_once()
                    item = runtime.submit.await_args.args[0]
                    self.assertEqual((item.source_kind, item.scope.kind, item.scope.owner),
                                     ("content_read", "public", self.bridge._reading_scope().owner))
                    self.assertEqual(item.card.url, url)
                    self.assertTrue(event.get_extra("_ffa_content_read_verified"))
                else:
                    runtime.submit.assert_not_awaited()
        self.bridge.requested_card.assert_not_awaited()
        runtime.set_grant.assert_not_awaited()
        runtime.submit.reset_mock()
        await self.bridge.read_completed(event, url, "标题", "公开摘要", (), lambda: True)
        self.assertEqual([c.args[0].source_kind for c in runtime.submit.await_args_list],
                         ["content_read"])
        self.bridge.requested_card.assert_awaited_once()
        runtime.set_grant.assert_not_awaited()

    def test_reader_binding_survives_cold_start_without_admitting_private_chat(self):
        from unittest.mock import patch
        from fat_fish.communication.model import key
        from fat_fish.core.identity import Role
        event = self.event("read")
        message = event.get_extra("_ffa_message_event")
        ref = key("ffa-reader", "account-read", "42", "principal", message.conversation.storage_key,
                  message.sender.subject)
        identities = SimpleNamespace(resolve_principal=lambda _: ("principal", Role.OWNER))
        runtime = SimpleNamespace(identities=identities, permissions=SimpleNamespace(conversation=lambda *_: None))
        self.bridge.gateway.communication = lambda: runtime
        self.bridge.options = lambda: {"content_cards": True}
        subject = self.bridge._reading_scope().owner
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            self.assertTrue(self.bridge.authorize_source(ref, subject))
            self.assertFalse(self.bridge.authorize_source(self.bridge.authorization_ref(message), "principal"))
            identities.resolve_principal = lambda _: ("principal", Role.MEMBER)
            self.assertFalse(self.bridge.authorize_source(ref, subject))
            identities.resolve_principal = lambda _: ("other", Role.OWNER)
            self.assertFalse(self.bridge.authorize_source(ref, subject))

    async def test_bot_knowledge_is_shared_without_sharer_or_private_evidence(self):
        import tempfile
        from unittest.mock import patch
        from fat_fish.core.identity import Role
        from fat_fish.memory.runtime import MemoryRuntime
        from fat_fish.memory.page_queries import dashboard_readings
        from test_memory_runtime import FaultBackend

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            root = Path(folder)
            (root / "ffa-living-memory.json").write_text('{"enabled":true,"content_cards":true}', encoding="utf-8")
            current = SimpleNamespace(principal_id="principal", role=Role.OWNER)
            permissions = SimpleNamespace(conversation=lambda *_: current)
            bridge = self.bridge
            bridge.gateway.path = root / "instance"
            bridge.gateway.communication = lambda: SimpleNamespace(permissions=permissions)
            bridge.settings = bridge.options()
            bridge.runtime = runtime = MemoryRuntime(root / "memory.db", FaultBackend,
                                                      authorize_source=bridge.authorize_source)
            await runtime.start()
            try:
                event = self.event("我不赞同这个观点")
                event.get_extra("_ffa_platform_admission").role = Role.OWNER
                message = event.get_extra("_ffa_message_event")
                private = bridge.scope(message.conversation, "principal")
                other = bridge.scope(message.conversation, "other")
                group = bridge.scope(self.event("群", group=True).get_extra("_ffa_message_event").conversation, "other")
                await runtime.set_enabled(group, True)
                await bridge.read_completed(event, "https://example.com", "科普", "天文知识", (),
                                            lambda: True, shareable=True)
                await bridge.read_completed(event, "https://www.bilibili.com/video/BV11TCgz8EFb",
                                            "登录", "登录知识", (), lambda: True, private_only=True)
                await bridge.read_completed(event, "https://example.org/unverified", "原范围", "受限知识", (),
                                            lambda: True)
                await bridge.sent(event)
                async def lookup(scope):
                    return await runtime.recall("知识", (scope,), require_keywords=True,
                                                reading_scopes=bridge.reading_scopes(scope))
                for _ in range(120):
                    if len(await lookup(private)) == 3:
                        break
                    await asyncio.sleep(.02)
                self.assertEqual(len(await lookup(private)), 3)
                self.assertEqual(await runtime.recall("知识", (private,)), [])
                self.assertEqual(len(dashboard_readings(runtime, private, bridge.reading_scopes(private))), 3)
                for audience in (other, group):
                    visible = await lookup(audience)
                    self.assertEqual(len(visible), 2)
                    self.assertTrue(any("登录知识" in x.text for x in visible))
                    hit = next(x for x in visible if "天文知识" in x.text)
                    self.assertIn("天文知识", hit.text)
                    self.assertNotIn("不赞同", hit.text)
                    self.assertIsNone(hit.speaker)
                    self.assertIsNone(hit.recorded_platform)
                search = runtime.backend.search
                runtime.backend.search = lambda *args: [
                    dict(point, score_details={"semantic_score": 0.99}) for point in search(*args)]
                chat = self.event("你还记得读过的天文知识吗？", platform="lark")
                chat.get_extra("_ffa_platform_admission").principal_id = "other"
                request = SimpleNamespace(system_prompt="")
                await bridge.augment(chat, request)
                self.assertIn("天文知识", request.system_prompt)
                self.assertIn("登录知识", request.system_prompt)
                self.assertNotIn("受限知识", request.system_prompt)
                self.assertNotIn("不赞同", request.system_prompt)
                self.assertNotIn("principal", request.system_prompt)
                from fat_fish.memory.reading_upgrade import publish_account_cards
                from fat_fish.memory.runtime import ContentCard, SourceEvent
                from fat_fish.communication.model import key
                old = bridge._reading_scope(private)
                url = "https://www.bilibili.com/video/BV1rUht6wEUW"
                ref = key("ffa-reader", "account", "42", "principal",
                          message.conversation.storage_key, message.sender.subject)
                legacy = SourceEvent("old", old, "旧版知识", old.owner, source_kind="content_read",
                                     role="confirmed", delivery_ref="old", source_ref=url, authorization_ref=ref,
                                     card=ContentCard("旧版", "旧版知识", url, excerpts=("旧摘录",)))
                self.assertEqual(await runtime.submit(legacy), "accepted")
                for _ in range(100):
                    if await runtime.exact_card(old, url):
                        break
                    await asyncio.sleep(.02)
                await publish_account_cards(bridge, runtime)
                for _ in range(100):
                    upgraded = await runtime.exact_card(bridge._reading_scope(), url)
                    if upgraded:
                        break
                    await asyncio.sleep(.02)
                self.assertTrue(upgraded)
                await publish_account_cards(bridge, runtime)
                self.assertEqual((await runtime.exact_card(bridge._reading_scope(), url))["card_version"], 1)
                self.assertEqual(len(dashboard_readings(runtime, private, bridge.reading_scopes(private), "旧版")), 1)
                self.assertEqual(len(await lookup(other)), 3)
                current.principal_id = "revoked"
                self.assertFalse(await runtime.evidence_active([hit]))
                self.assertEqual(await lookup(other), [])
            finally:
                await runtime.close()

    async def test_panel_requires_explicit_verified_private_request(self):
        from fat_fish.memory.page_api import ManagedPage

        page = ManagedPage(None, ())
        page.bridge = lambda: SimpleNamespace(runtime=self.bridge.runtime, options=lambda: {"enabled": True})
        self.bridge.runtime.ready = True
        self.bridge.gateway.context = SimpleNamespace(get_registered_star=lambda _: SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(page_api=page)))
        for platform in ("qq", "lark"):
            issued = await page.dispatch("session", "dashboard", {})
            command = "/memory panel " + issued["challenge"]
            for event in (self.event(command, platform=platform, group=True),
                          self.event("授权", platform=platform), self.event(command, platform=platform)):
                message, admission, _ = self.bridge._turn(event)
                answer = await self.bridge.command(event, message, admission, command.split())
                if message.text == command and message.conversation.kind is ChatKind.PRIVATE:
                    self.assertIn("已授权", answer)
                else:
                    self.assertIn("没有操作", answer)
            self.assertEqual(page.sessions[issued["session"]].scope.owner, "principal")

    async def test_remember_validates_explicit_content(self):
        from unittest.mock import AsyncMock

        self.bridge.runtime.submit = AsyncMock(return_value="accepted")
        for platform in ("qq", "lark"):
            for event in (self.event("/memory remember 我喜欢茶", platform=platform),
                          self.event("/memory remember 引用：不适用", platform=platform),
                          self.event("/memory remember 我喜欢茶", platform=platform, group=True)):
                message, admission, _ = self.bridge._turn(event)
                await self.bridge.command(event, message, admission, message.text.split())
        self.assertEqual(self.bridge.runtime.submit.await_count, 2)
        for call in self.bridge.runtime.submit.await_args_list:
            self.assertEqual(call.args[0].source_kind, "explicit_fact")
            self.assertEqual(call.args[0].text, "我喜欢茶")

    async def test_confirmed_delivery_uses_original_user_text_only(self):
        event = self.event("我喜欢桂花茶")
        self.assertEqual(self.bridge.runtime.events, [])
        await self.bridge.sent(event, streamed_text="也许你喜欢牛奶")
        item, = self.bridge.runtime.events
        self.assertEqual(item.text, "我喜欢桂花茶")
        self.assertEqual(item.role, "user")
        self.assertTrue(item.delivery_ref)

    async def test_quote_and_tool_material_are_excluded(self):
        for event in (
            self.event("张三说：“我喜欢芒果”"),
            self.event("工具返回：用户喜欢芒果"),
            self.event("我喜欢桂花茶", reply_to="other"),
            self.event("我喜欢桂花茶", group=True),
        ):
            await self.bridge.sent(event)
        self.assertEqual(self.bridge.runtime.events, [])

    async def test_linked_private_scopes_share_but_groups_do_not(self):
        qq = self.event("我喜欢桂花茶")
        lark = self.event("我喜欢桂花茶", platform="lark")
        group = self.event("我喜欢桂花茶", group=True)
        scopes = [self.bridge.scope(event.get_extra("_ffa_message_event").conversation, "principal")
                  for event in (qq, lark, group)]
        self.assertEqual(scopes[0], scopes[1])
        self.assertNotEqual(scopes[0], scopes[2])

    async def test_legacy_persona_uses_actual_automatic_capture_policy(self):
        event = self.event("我需要另外请你记住吗")
        request = SimpleNamespace(system_prompt="保留人格。\n跨会话记忆写入：调用memorize_long_term_memory。")
        await self.bridge.augment(event, request)
        self.assertIn("保留人格", request.system_prompt)
        self.assertNotIn("memorize_long_term_memory", request.system_prompt)
        self.assertIn("自动筛选合格事实", request.system_prompt)

    async def test_memory_attribution_is_independent_of_the_current_chat(self):
        from dataclasses import replace

        event = self.event("我在哪个平台说的？", platform="qq")
        message = event.get_extra("_ffa_message_event")
        scope = self.bridge.scope(message.conversation, "principal")
        original_recall = self.bridge.runtime.recall
        legacy, = await original_recall(message.text, (scope,))
        bili = replace(legacy, memory_id="bili", recorded_platform="bilibili")
        inferred = replace(legacy, memory_id="inferred", direct=False, extraction_platform="qq")

        async def recall(*args, **kwargs):
            return [legacy, bili, inferred]

        self.bridge.runtime.recall = recall
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        evidence = json.loads(request.system_prompt.splitlines()[-1])
        self.assertEqual([row["记录平台"] for row in evidence], [None, "B 站", None])
        self.assertIn("不能根据当前聊天平台", request.system_prompt)
        response = await self.bridge.command(event, message, event.get_extra("_ffa_platform_admission"),
                                             ["/memory", "search", "桂花茶"])
        self.assertIn("记录平台：B 站", response)
        self.assertIn("记录平台：无法确认", response)
        self.assertIn("提炼记录平台：QQ", response)
        question = self.event("请分别说明这些记忆在哪个平台记录。")
        query = question.get_extra("_ffa_message_event")
        lookup = await self.bridge.source_lookup(question, query, question.get_extra("_ffa_platform_admission"),
                                                 lambda: True)
        self.assertIn("记录平台：无法确认", lookup)
        self.assertIn("记录平台：B 站", lookup)
        self.assertNotIn("记录平台：QQ", lookup)
        unrelated = self.event("这段视频在哪个平台记录？")
        self.assertIsNone(await self.bridge.source_lookup(unrelated, unrelated.get_extra("_ffa_message_event"),
                                                        unrelated.get_extra("_ffa_platform_admission"), lambda: True))
        await self.bridge.sent(self.event("我在 QQ 告诉过你的验收代号是什么？请再说一句。"))
        await self.bridge.sent(question)
        self.assertEqual(self.bridge.runtime.events, [])

    async def test_revoked_evidence_blocks_later_send(self):
        event = self.event("我喜欢什么")
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        self.assertIn("桂花茶", request.system_prompt)
        self.assertTrue(event.get_extra("_ffa_memory_injected"))
        self.assertTrue(await self.bridge.reply_valid(event))
        self.bridge.runtime.active = False
        self.assertFalse(await self.bridge.reply_valid(event))

    async def test_fresh_card_read_does_not_bind_reply_to_previous_card_version(self):
        self.bridge.settings["content_cards"] = True
        event = self.event("Please read https://example.org/article")
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(event, request)
        self.assertFalse(event.get_extra("_ffa_memory_evidence"))
        self.assertTrue(await self.bridge.reply_valid(event))

    async def test_external_read_does_not_recall_even_without_cards(self):
        from fat_fish.integrations.web_search import prepare_external_scope
        from unittest.mock import patch
        from unittest.mock import AsyncMock

        recall = self.bridge.runtime.recall = AsyncMock(return_value=())
        for cards in (False, True):
            self.bridge.settings["content_cards"] = cards
            for text in ("请完整阅读这个网页 https://example.com/", "帮我联网查天气",
                         "https://bili2233.cn/WwyB8Wv 看一下这个视频，说说晓燕老师的主要观点是啥"):
                event = self.event(text)
                with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", AsyncMock(return_value="external")):
                    await prepare_external_scope(None, event)
                await self.bridge.augment(event, SimpleNamespace(system_prompt=""))
            follow = self.event("看一下这个视频，说说晓燕老师的主要观点是啥")
            follow.set_extra("_ffa_qq_previous_card_read", ("url", lambda: True))
            await self.bridge.augment(follow, SimpleNamespace(system_prompt=""))
        recall.assert_not_awaited()
        for text in ("你还记得上次读过什么吗 https://example.com/", "我喜欢什么茶"):
            event = self.event(text)
            with patch("fat_fish.commands.contextual_intent.classify_scoped_intent", AsyncMock(return_value="recall")) as classify:
                await prepare_external_scope(None, event)
                self.assertEqual(classify.await_count, int("https://" in text))
            await self.bridge.augment(event, SimpleNamespace(system_prompt=""))
        self.assertEqual(recall.await_count, 2)

    async def test_current_bilibili_comments_exclude_general_memory_recall(self):
        from unittest.mock import AsyncMock

        self.bridge.runtime.recall = AsyncMock(wraps=self.bridge.runtime.recall)
        cases = (
            "https://www.bilibili.com/video/BV1QUW46oEHM\n我说的事这个视频的评论区",
            "再看看呢，评论区都在讨论什么",
        )
        for question in cases:
            with self.subTest(question=question):
                event = self.event(question)
                event.set_extra("_ffa_external_scope", "external")
                request = SimpleNamespace(system_prompt="当前人格")
                await self.bridge.augment(event, request)
                self.assertIn("当前人格", request.system_prompt)
                self.assertFalse(event.get_extra("_ffa_memory_evidence"))
        self.bridge.runtime.recall.assert_not_awaited()

        ordinary = self.event("我喜欢喝什么茶")
        request = SimpleNamespace(system_prompt="")
        await self.bridge.augment(ordinary, request)
        self.bridge.runtime.recall.assert_awaited_once()
        self.assertIn("桂花茶", request.system_prompt)

    async def test_verified_interaction_uses_public_bot_subject_and_current_source(self):
        from unittest.mock import AsyncMock, patch
        from fat_fish.core.identity import Role

        message = self.event("公开回复").get_extra("_ffa_message_event")
        self.bridge.settings["content_cards"] = True
        current = SimpleNamespace(principal_id="principal", role=Role.OWNER)
        permissions = SimpleNamespace(conversation=lambda *_: current)
        self.bridge.gateway.communication = lambda: SimpleNamespace(permissions=permissions)
        self.bridge.options = lambda: {"content_cards": True}
        runtime = SimpleNamespace(enabled=AsyncMock(return_value=True), submit=AsyncMock(return_value="accepted"))
        url = "https://www.bilibili.com/opus/1234"
        origin = self.bridge.authorization_ref(message)
        args = runtime, "op", "principal", url, origin, "60", "42", 100, True
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            self.assertEqual(await self.bridge._record_publication_experience(*args), "accepted")
            item = runtime.submit.await_args.args[0]
            self.assertEqual((item.scope.kind, item.principal, item.source_kind),
                             ("public", self.bridge.bot_experience_subject("42"), "public_activity"))
            self.assertEqual(item.source_ref, url)
            self.assertIsNone(item.card)
            self.assertIn("公开回复", item.text)
            current.role = Role.MEMBER
            self.assertEqual(await self.bridge._record_publication_experience(*args), "denied")
        runtime.submit.assert_awaited_once()

    async def test_bili_feedback_only_submits_private_explicit_content_evidence(self):
        message = self.event("这条片子很好").get_extra("_ffa_message_event")
        group = self.event("这条片子很好", group=True).get_extra("_ffa_message_event")
        url = "https://www.bilibili.com/video/BV1xx411c7mD?from=test"
        self.assertEqual(await self.bridge.record_content_feedback(
            message, "principal", url, message.text, lambda: False), "disabled")
        self.assertEqual(await self.bridge.record_content_feedback(
            group, "principal", url, group.text, lambda: True), "invalid")
        await self.bridge.record_content_feedback(message, "principal", url, message.text, lambda: True)
        item, = self.bridge.runtime.events
        self.assertEqual((item.scope.kind, item.scope.owner, item.source_kind), ("private", "principal", "content_feedback"))
        self.assertEqual(item.source_ref, "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(item.text, message.text)
        self.assertIsNone(item.card)

    async def test_auth_change_skips_capture(self):
        event = self.event("我喜欢桂花茶")
        event.set_extra("_ffa_platform_authorize", lambda: False)
        await self.bridge.sent(event)
        self.assertEqual(self.bridge.runtime.events, [])

    async def test_bot_read_card_has_independent_subject_and_no_user_recall_grant(self):
        import tempfile
        from unittest.mock import ANY, AsyncMock, patch
        from fat_fish.core.identity import Role
        from fat_fish.memory.runtime import MemoryRuntime
        from fat_fish.tasks.bili_exploration import MIN_EXPLORATION_VIDEO_VIEWS
        from fat_fish.tasks.owner_reads import OwnerReadTasks
        from test_memory_runtime import FaultBackend

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            root = Path(folder)
            (root / "ffa-living-memory.json").write_text('{"enabled":true,"content_cards":true}', encoding="utf-8")
            current = SimpleNamespace(principal_id="principal", role=Role.OWNER)
            permissions = SimpleNamespace(conversation=lambda *_: current)
            self.bridge.gateway.path = root / "instance"
            self.bridge.gateway.communication = lambda: SimpleNamespace(permissions=permissions)
            self.bridge.settings = self.bridge.options()
            self.bridge.runtime = runtime = MemoryRuntime(root / "memory.db", FaultBackend,
                                                           authorize_source=self.bridge.authorize_source)
            await runtime.start()
            try:
                message = self.event("/bili explore").get_extra("_ffa_message_event")
                doc = {"origin": "bot_exploration", "status": "complete", "metadata": {"title": "公开素材"},
                       "reading_mode": "public_subtitles", "authentication": "anonymous",
                       "summary": {"status": "generated", "text": (
                           "**公开证据摘要**\n- **来源**：https://www.bilibili.com/video/BV1FAke00000\n"
                           "**正文内容要点**：**字幕描述**了一段太空漫游。\n- **范围**：未核验画面。"
                       )},
                       "source": {"kind": "video", "native_id": "BV1FAke00000",
                                  "url": "https://www.bilibili.com/video/BV1FAke00000"}}

                async def allowed():
                    return True

                self.assertEqual(await self.bridge.exploration_completed(message, "principal", "partial",
                                       {**doc, "status": "partial"}, allowed), "insufficient_evidence")
                self.assertEqual(await self.bridge.exploration_completed(message, "principal", "no-summary",
                                       {**doc, "summary": {"status": "unavailable"}}, allowed), "insufficient_evidence")
                settings = {"global_features": {"webresearch": True}, "external_interests": {
                    "bot": {"assistant": {"enabled": True, "revision": 3, "topics": {"公开素材": {}}}},
                }}
                provider_read = AsyncMock(return_value=({
                    key: value for key, value in doc.items() if key not in {"origin", "summary"}
                }, None))
                summarize = AsyncMock(return_value=doc["summary"])
                tasks = OwnerReadTasks(
                    root / "queue.db", lambda: SimpleNamespace(authorize=lambda _: current), lambda: settings,
                    summarizer=SimpleNamespace(choose=AsyncMock(), summarize=summarize),
                    memory_handoff=self.bridge.exploration_completed,
                )
                with patch("fat_fish.tasks.bili_exploration.read_video_play_count",
                           AsyncMock(return_value=MIN_EXPLORATION_VIDEO_VIEWS)), patch(
                    "fat_fish.integrations.bili_chat_video.video_overview", provider_read
                ):
                    ident = tasks.submit_exploration(message, "principal", doc["source"]["url"])
                    for _ in range(3):
                        self.assertTrue(await tasks.scheduler.executor.run_once())
                    outcome = tasks.status(message, "principal", ident)
                self.assertEqual(outcome["result"]["experience"], "accepted")
                provider_read.assert_awaited_once_with(doc["source"]["url"], account_reads=False,
                                                       authorize=ANY, extended=True)
                summarize.assert_awaited_once()
                bot = self.bridge.bot_experience_subject("42")
                bot_scope = self.bridge.public_scope(bot)
                self.assertNotEqual(bot_scope, self.bridge.public_scope("principal"))
                for _ in range(100):
                    hits = await runtime.recall("公开素材", (bot_scope,))
                    if hits:
                        break
                    await asyncio.sleep(.02)
                self.assertTrue(hits and hits[0].card_id)
                self.assertIn("公开字幕", hits[0].text)
                self.assertIn("未核验画面、音频", hits[0].text)
                completed = hits[0].occurred_at
                today = await self.bridge.daily_bot_readings("42", completed - 120, completed + 120)
                previous_day = await self.bridge.daily_bot_readings("42", completed - 240, completed - 120)
                self.assertEqual([row.card_id for row in today], [hits[0].card_id])
                self.assertEqual(previous_day, ())
                fit = await self.bridge.recommend_read_experiences("42", ("公开素材",))
                self.assertEqual(fit[0][0], doc["source"]["url"])
                self.assertEqual(fit[0][2].synopsis, "字幕描述了一段太空漫游。")
                self.assertEqual(await self.bridge.recommend_read_experiences("42", ("其他主题",)), ())
                self.assertEqual(await self.bridge.recommend_read_experiences(
                    "42", ("公开素材",), required_card=(fit[0][0], fit[0][2].event_id)), fit)
                self.assertEqual(await self.bridge.recommend_read_experiences(
                    "42", ("公开素材",), required_card=(fit[0][0], "previous-reading")), ())
                user = self.bridge.scope(message.conversation, "principal")
                self.assertEqual(await runtime.recall("公开素材", (user,), principal="principal",
                                                      purpose="private_chat"), [])
                shared, = await runtime.recall("公开素材", (user,), require_keywords=True,
                                               reading_scopes=self.bridge.reading_scopes(user))
                self.assertEqual(shared.card_id, hits[0].card_id)
                self.assertIsNone(shared.recorded_platform)
                restricted = dict(doc, authentication="verified_bot", reading_mode="account_subtitles",
                                  metadata={"title": "受限素材"},
                                  summary={"status": "generated", "text": "视频讲解。" * 51})
                self.assertEqual(await self.bridge.exploration_completed(
                    message, "principal", "private", restricted, allowed), "accepted")
                for _ in range(100):
                    limited = await runtime.recall("受限素材", (self.bridge._reading_scope(),),
                                                   require_keywords=True)
                    if limited:
                        break
                    await asyncio.sleep(.02)
                self.assertTrue(limited)
                self.assertIn(doc["source"]["url"], limited[0].text)
                self.assertEqual(await self.bridge.recommend_read_experiences("42", ("受限素材",)), ())
                (_, _, saved), = await self.bridge.recommend_read_experiences(
                    "42", ("受限素材",), shared_readings=True)
                self.assertIn("视频讲解。" * 35, saved.synopsis)
                partial = dict(doc, status="partial", reading_mode="public_context_sample",
                               description="模组的测试版本", text="", summary={
                                   "status": "generated", "text": "内容概括：作者发布了测试版整合包。"})
                self.assertEqual(await self.bridge.exploration_completed(
                    message, "principal", "weaker", partial, allowed), "duplicate")
                partial["source"] = dict(doc["source"], native_id="BV1WUCkzQEv9",
                                         url="https://www.bilibili.com/video/BV1WUCkzQEv9")
                self.assertEqual(await self.bridge.exploration_completed(
                    message, "principal", "empty", dict(partial, description=""), allowed), "insufficient_evidence")
                self.assertEqual(await self.bridge.exploration_completed(
                    message, "principal", "partial", partial, allowed), "accepted")
                for _ in range(100):
                    found = await runtime.recall("BV1WUCkzQEv9", (user,), require_keywords=True,
                                                 reading_scopes=self.bridge.reading_scopes(user))
                    if found:
                        break
                    await asyncio.sleep(.02)
                self.assertEqual(len(found), 1)
                self.assertIn("部分阅读", found[0].text)
                self.assertIn("测试版整合包", found[0].text)
                self.assertEqual(await runtime.recall("受限素材", (user,), require_keywords=True), [])
                current.role = Role.MEMBER
                self.assertFalse(await runtime.evidence_active(limited))
                self.assertFalse(await runtime.evidence_active(hits))
            finally:
                await runtime.close()
