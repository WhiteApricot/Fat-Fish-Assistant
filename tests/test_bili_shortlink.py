"""Short-link network bounds and fallback behavior using offline fixtures."""
from contextlib import asynccontextmanager
import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.integrations import bili_shortlink, web_search


class ShortLinkTests(unittest.IsolatedAsyncioTestCase):
    def test_share_domain_is_claimed_before_generic_web_and_validated(self):
        url = "https://bili2233.cn/Example"
        self.assertEqual(bili_shortlink.canonical_shortlink(url + "/?tracking=1#share"), url)
        route = web_search.platform_read_gateway().route(url, public_only=True)
        self.assertEqual(route.platform, "bilibili")
        self.assertIsNone(route.reference)
        for invalid in ("http://bili2233.cn/First", "https://user@bili2233.cn/First",
                        "https://bili2233.cn:8080/First", "https://bili2233.cn/a/b",
                        "https://bili2233.cn.invalid/First"):
            self.assertIsNone(bili_shortlink.canonical_shortlink(invalid))
        self.assertFalse(web_search.bilibili_read.claims("https://bili2233.cn.invalid/First"))

    async def test_expansion_keeps_credentials_and_destination_out_of_transport(self):
        resolver = SimpleNamespace(close=AsyncMock())
        calls = []

        @asynccontextmanager
        async def send(url, **kwargs):
            calls.append((url, kwargs))
            location = "/Second?tracking=unused" if len(calls) == 1 else "//www.bilibili.com/opus/123?other=unused"
            yield SimpleNamespace(status=302, headers=SimpleNamespace(getall=lambda *_: [location]))

        client = SimpleNamespace(get=send)

        @asynccontextmanager
        async def client_context(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            self.assertIsInstance(kwargs["cookie_jar"], bili_shortlink.aiohttp.DummyCookieJar)
            self.assertNotIn("headers", kwargs)
            self.assertNotIn("auth", kwargs)
            yield client

        with patch.object(bili_shortlink, "_PublicShortResolver", return_value=resolver), patch.object(
            bili_shortlink.aiohttp, "TCPConnector"
        ), patch.object(bili_shortlink.aiohttp, "ClientSession", side_effect=client_context):
            result = await bili_shortlink.expand_bilibili_shortlink("https://b23.tv/First?tracking=unused#ignore",
                                                                  lambda: True)
        self.assertEqual(result.url, "https://www.bilibili.com/opus/123")
        self.assertEqual(calls, [("https://b23.tv/First", {"allow_redirects": False}),
                                 ("https://b23.tv/Second", {"allow_redirects": False})])
        resolver.close.assert_awaited_once()

    async def test_redirect_and_dns_boundaries_do_not_contact_foreign_or_private_addresses(self):
        helper = Mock()
        resolver = SimpleNamespace(close=AsyncMock())

        @asynccontextmanager
        async def send(url, **kwargs):
            helper(url)
            yield SimpleNamespace(status=302, headers=SimpleNamespace(getall=lambda *_: [location]))

        client = SimpleNamespace(get=send)

        @asynccontextmanager
        async def client_context(**kwargs):
            yield client

        with patch.object(bili_shortlink, "_PublicShortResolver", return_value=resolver), patch.object(
            bili_shortlink.aiohttp, "TCPConnector"
        ), patch.object(bili_shortlink.aiohttp, "ClientSession", side_effect=client_context):
            for location in ("//example.com/opus/123", "//127.0.0.1/opus/123", "//b23.tv@host.test/Next",
                             "https://www.bilibili.com:80/opus/123", "http://t.bilibili.com/123",
                             "https://www.bilibili.com/unsupported/123", "https://b23.tv/First"):
                with self.subTest(location=location):
                    helper.reset_mock()
                    self.assertIsNone(await bili_shortlink.expand_bilibili_shortlink("https://b23.tv/First",
                                                                                    lambda: True))
                    helper.assert_called_once_with("https://b23.tv/First")
            for original in ("https://b23.tv.evil.test/First", "https://user@b23.tv/First",
                             "http://b23.tv/First", "https://b23.tv:80/First", "https://b23.tv/a/b"):
                with self.subTest(original=original):
                    helper.reset_mock()
                    self.assertIsNone(await bili_shortlink.expand_bilibili_shortlink(original, lambda: True))
                    helper.assert_not_called()

        pinned = SimpleNamespace(resolve=AsyncMock(), close=AsyncMock())
        with patch.object(bili_shortlink, "DefaultResolver", return_value=pinned):
            check = bili_shortlink._PublicShortResolver()
        for address in ("127.0.0.1", "169.254.169.254", "::ffff:127.0.0.1", "ff02::1"):
            with self.subTest(address=address):
                pinned.resolve.return_value = [{"host": "1.1.1.1"}, {"host": address}]
                with self.assertRaises(OSError):
                    await check.resolve("b23.tv", 443)
        pinned.resolve.return_value = [{"host": "1.1.1.1"}]
        self.assertEqual(await check.resolve("b23.tv", 443), pinned.resolve.return_value)
        with self.assertRaises(OSError):
            await check.resolve("example.com", 443)

    async def test_web_read_uses_canonical_platform_evidence_and_rechecks_scope(self):
        class FunctionTool:
            def __init__(self, name, **options):
                self.name = name

        module = ModuleType("astrbot.core.agent.tool")
        module.FunctionTool = FunctionTool
        module.ToolSet = list
        short = "https://b23.tv/First"
        shared = "https://bili2233.cn/First"
        canonical = "https://www.bilibili.com/opus/123"
        evidence = json.dumps({
            "source": {"url": canonical}, "status": "partial", "text": "", "metadata": {},
        })
        direct = "https://www.bilibili.com/video/BV1K3s66sEaw"
        for mode, text in (
            ("accepted", f"请阅读 {short}"),
            ("shared", f"【示例标题-哔哩哔哩】 {shared}\n请阅读"),
            ("revoked", f"请阅读 {short}"),
            ("unresolved", f"请阅读 {short}"),
            ("coalesced", f"{direct}\n这是个啥啊"),
            ("explicit", f"读一下这个：{direct}"),
            ("bare", direct),
            ("search", f"搜索这个视频 {direct}"),
        ):
            source = SimpleNamespace(text=text, conversation=SimpleNamespace(storage_key="scope"))
            state = {"_ffa_message_event": source, "_ffa_platform_admission": SimpleNamespace(principal_id="principal")}
            event = SimpleNamespace(message_str=source.text, get_extra=state.get, set_extra=state.__setitem__)
            request = SimpleNamespace(func_tool=None, system_prompt="")

            if mode == "coalesced":
                event.set_extra("_ffa_bili_video_intent", ("content", frozenset(), False))
            elif mode not in {"bare", "search"}:
                event.set_extra("_ffa_external_scope", "read")

            async def expand(url, allowed):
                self.assertEqual(url, shared if mode == "shared" else short)
                self.assertTrue(allowed())
                if mode == "revoked":
                    state["_ffa_reply_superseded"] = True
                return bili_shortlink.resolve(canonical) if mode != "unresolved" else None

            read = AsyncMock(return_value=evidence)
            with patch.dict(sys.modules, {module.__name__: module}), patch.object(
                web_search, "bind_native_tool"
            ), patch.object(web_search.bilibili_read, "read", read), patch.object(
                bili_shortlink, "expand_bilibili_shortlink", side_effect=expand
            ), patch.object(web_search, "DeepSeekChatBot") as generic_web:
                tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="fixture")
                await web_search.read_requested_page(event, request, tool)
                generic_web.assert_not_called()
            if mode in {"accepted", "shared", "coalesced", "explicit"}:
                target = canonical if mode in {"accepted", "shared"} else direct
                read.assert_awaited_once_with(bili_shortlink.resolve(target), include_comments=False,
                                              owner_dynamic=False, public_only=True)
            elif mode in {"revoked", "unresolved"}:
                read.assert_not_awaited()
                self.assertIn("权限已变化" if mode == "revoked" else "短链接未能安全解析", request.system_prompt)
            else:
                self.assertIsNone(tool)
                read.assert_not_awaited()

    def test_qq_card_followup_expires_and_cannot_reuse_an_intervening_turn(self):
        from fat_fish.integrations.qq_bili_card import RecentCardReads

        now = [100]
        history = RecentCardReads(clock=lambda: now[0])
        scope = ("principal", "account", "private-room")
        other = ("principal", "account", "other-room")
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        turn, previous = history.begin(scope)
        self.assertIsNone(previous)
        history.remember(scope, turn, url, ("source-input",))
        self.assertIsNone(history.begin(other)[1])
        followed, previous = history.begin(scope)
        self.assertEqual(previous.url, url)
        self.assertEqual(previous.inputs, ("source-input",))
        now[0] += 119
        history.remember(scope, followed, url, ("followup-input",), previous)
        self.assertEqual(history.begin(scope)[1].expires, 220)
        now[0] += 2
        history.remember(scope, followed, url, ("late-finish",), previous)
        self.assertIsNone(history.begin(scope)[1])

        permit = [True]
        turn, _ = history.begin(scope)
        history.remember(scope, turn, url, ("quote",), source_allowed=lambda: permit[0])
        quoted = history.entries[scope][1]
        self.assertTrue(history.current(quoted))
        permit[0] = False
        self.assertIsNone(history.begin(scope)[1])

    def test_qq_failed_read_retains_original_scope_for_bounded_same_chat_retry(self):
        from fat_fish.integrations.qq_bili_card import RecentCardReads

        now = [10]
        history = RecentCardReads(clock=lambda: now[0])
        scope = ("principal", "account", "private-room")
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        read_scope = (False, frozenset({"comments"}), 1, False)
        turn, _ = history.begin(scope)
        history.remember(scope, turn, url, ("source",), retry_scope=read_scope)
        now[0] += 650
        self.assertIsNone(history.begin(("principal", "account", "other-room"))[1])
        retry, prior = history.begin(scope)
        self.assertEqual(prior.retry_scope, read_scope)
        history.remember(scope, retry, url, ("retry",), prior, retry_scope=read_scope)
        now[0] += 251
        self.assertIsNone(history.begin(scope)[1])

    async def test_qq_card_then_short_followup_reads_the_same_bv_with_recall_checks(self):
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role

        class FunctionTool:
            def __init__(self, name, **options):
                self.name = name

        module = ModuleType("astrbot.core.agent.tool")
        module.FunctionTool = FunctionTool
        module.ToolSet = list
        short = "https://b23.tv/First"
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        old = "https://www.bilibili.com/video/BV1K3s66sEaw"
        evidence = json.dumps({"source": {"url": url}, "status": "partial",
                               "metadata": {"title": "指定视频"}, "danmaku": {"status": "sampled"}}, ensure_ascii=False)

        def entry(text, *, intent="content", **extras):
            room = SimpleNamespace(kind=ChatKind.PRIVATE, storage_key="scope", provider=SimpleNamespace(platform="qq"))
            state = {"_ffa_message_event": SimpleNamespace(text=text, conversation=room),
                     "_ffa_platform_admission": SimpleNamespace(principal_id="principal", role=Role.OWNER), **extras}
            event = SimpleNamespace(message_str=text, get_extra=state.get, set_extra=state.__setitem__)
            event.set_extra("_ffa_bili_video_intent",
                            (intent, frozenset({"comments"}) if intent == "evidence" else frozenset(), False))
            request = SimpleNamespace(func_tool=None, system_prompt=f"另一视频 {old} 的上下文。")
            return event, request, state

        read = AsyncMock(return_value=evidence)
        expand = AsyncMock(return_value=bili_shortlink.resolve(url))
        unrevoked = [True]
        with patch.dict(sys.modules, {module.__name__: module}), patch.object(
            web_search, "bind_native_tool"
        ), patch.object(web_search.bilibili_read, "read", read), patch.object(
            bili_shortlink, "expand_bilibili_shortlink", expand
        ), patch.object(web_search, "DeepSeekChatBot") as generic:
            card_event, card_request, card_state = entry(
                f"{short}\n概括一下视频内容", _ffa_qq_card_links=(short,))
            tool = web_search.offer_search(card_event, card_request, {}, may_search=lambda: True, resolved_key="")
            self.assertIsNotNone(tool)
            await web_search.read_requested_page(card_event, card_request, tool)
            self.assertEqual(card_state["_ffa_qq_card_read_receipt"], (url, False, None))
            self.assertIn("media_fallback", card_request.system_prompt)
            self.assertNotIn("上次留存的字幕", card_request.system_prompt)
            expand.assert_awaited_once()

            linked = (url, lambda: unrevoked[0])
            quote, quote_request, quote_state = entry(
                "重新看一下这个视频，说一两句它讲了什么", _ffa_verified_qq_quote_card=linked,
            )
            tool = web_search.offer_search(quote, quote_request, {}, may_search=lambda: True, resolved_key="")
            self.assertIsNotNone(tool)
            await web_search.read_requested_page(quote, quote_request, tool)
            self.assertEqual(quote_state["_ffa_qq_card_read_receipt"], (url, False, None))
            self.assertIs(quote_state["_ffa_qq_card_followup_authorized"], linked[1])
            for question in ("求笑点解析", "帮我解释一下这段视频的笑点", "这个梗是什么", "这个笑点在哪？"):
                with self.subTest(question=question):
                    event, request, state = entry(question, _ffa_qq_previous_card_read=linked)
                    tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="")
                    self.assertIsNotNone(tool)
                    await web_search.read_requested_page(event, request, tool)
                    self.assertEqual(read.await_args.args[0].url, url)
                    self.assertEqual(state["_ffa_qq_card_read_receipt"], (url, True, None))
                    self.assertIn("只回答这条视频", request.system_prompt)
                    self.assertNotIn("上次留存的字幕", request.system_prompt)
            expand.assert_awaited_once()
            event, request, state = entry("重新看一下，看看评论区最好笑的评论是啥", intent="evidence",
                                          _ffa_qq_previous_card_read=linked)
            with patch("fat_fish.integrations.bili_chat_video.focused_video_read",
                       new=AsyncMock(return_value=evidence)) as focused:
                tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="")
                self.assertIsNotNone(tool)
                await web_search.read_requested_page(event, request, tool)
                focused.assert_awaited_once()
                self.assertEqual(focused.await_args.args, (url, frozenset({"comments"}), 1))
                self.assertEqual(state["_ffa_qq_card_read_receipt"], (url, True, None))
            comments = json.dumps({"source": {"url": url}, "status": "partial",
                                   "comments": {"status": "sampled", "items": [{"text": "新热评"}]}},
                                  ensure_ascii=False)
            event, request, state = entry("重新看一下，评论区最好笑的评论是哪条", intent="evidence",
                                          _ffa_verified_qq_quote_card=(short, linked[1]))
            with patch("fat_fish.integrations.bili_chat_video.focused_video_read",
                       new=AsyncMock(return_value=comments)) as focused:
                tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="")
                self.assertIsNotNone(tool)
                await web_search.read_requested_page(event, request, tool)
                self.assertEqual(focused.await_args.args, (url, frozenset({"comments"}), 1))
                self.assertIn("本轮已成功获取该视频的评论资料", request.system_prompt)
                self.assertIn("新热评", request.system_prompt)
                self.assertNotIn("评论样本 1 条", request.system_prompt)
                self.assertEqual(request.system_prompt.count("像平时聊天一样先回答用户问的内容"), 1)
                self.assertEqual(state["_ffa_qq_card_read_receipt"], (url, False, None))
            for question in ("晚安", "请再搜一下这个梗", "其他视频的评论区最好笑的评论是啥"):
                event, request, _ = entry(question, intent="chat", _ffa_qq_previous_card_read=linked)
                self.assertIsNone(web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key=""))
            event, request, state = entry("求笑点解析", _ffa_qq_previous_card_read=linked)
            tool = web_search.offer_search(event, request, {}, may_search=lambda: True, resolved_key="")
            count = read.await_count
            unrevoked[0] = False
            await web_search.read_requested_page(event, request, tool)
            self.assertEqual(read.await_count, count)
            self.assertNotIn("_ffa_qq_card_read_receipt", state)
            self.assertIn("权限已变化", request.system_prompt)
            generic.assert_not_called()

    async def test_owner_read_command_enqueues_only_canonical_authorized_target(self):
        from pathlib import Path
        import tempfile
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = PlatformGateway(private=Path(folder))
        message = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE,
                                                               provider=SimpleNamespace(platform="qq")))
        owner = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        tasks = SimpleNamespace(authorized=Mock(return_value=True), submit=Mock(return_value="task"),
                                scheduler=SimpleNamespace(notify=Mock()))
        link = "https://b23.tv/Valid"
        canonical = "https://www.bilibili.com/opus/123"
        with patch.object(gateway, "_start_external_reads", return_value=tasks), patch.object(
                bili_shortlink, "expand_bilibili_shortlink", new=AsyncMock(return_value=bili_shortlink.resolve(canonical))
        ) as expand:
            result = await gateway._bili_command(None, message, owner, ("/bili", "read", link), object())
            self.assertIn("已入队", result)
            expand.assert_awaited_once()
            tasks.submit.assert_called_once_with(message, "principal", canonical)
            tasks.scheduler.notify.assert_called_once()

            tasks.authorized.return_value = False
            tasks.submit.reset_mock()
            expand.reset_mock()
            result = await gateway._bili_command(None, message, owner, ("/bili", "read", link), object())
            self.assertIn("未获准", result)
            expand.assert_not_awaited()
            tasks.submit.assert_not_called()
