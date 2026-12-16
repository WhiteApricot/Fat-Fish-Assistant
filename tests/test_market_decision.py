"""Review analysis must never grant permissions or trust malformed model output."""
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_review as review


class DecisionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        self.worker = AsyncMock()
        self.worker._complete.return_value = '{"decision":"allow","summary":"可能创建后台任务"}'
        factory = patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=self.worker)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def proposal(self, *names, aliases=None):
        row = dict(name="demo", version="1", host="fixture", sha256="1"*64,
                   review=[{"capability": name} for name in names], aliases=aliases or {})
        review.remember(self.root, row)
        return review.overlay.draft(self.root, row)

    async def test_advice_never_writes_approval_or_grants(self):
        p = self.proposal("add_job")
        for decision in ("allow", "manual", "deny"):
            response = {"decision": decision, "summary": "请核对任务时间"}
            self.worker._complete.return_value = json.dumps(response)
            self.assertEqual(await review.analyze_decision(self.root, p), response)
            self.assertEqual(await review.advise(self.root, p), response["summary"])
            self.assertEqual(review.reviews(self.root)[0]["status"], "pending")
            self.assertFalse(review._tools_file(self.root).exists())

    async def test_suggestion_is_bounded_and_advisory(self):
        p = self.proposal("get_forward_msg", "get_forward_msg", "persona_write")
        response = {"decision": "allow", "summary": "可读取合并转发", "suggestion": "试" * 300}
        self.worker._complete.return_value = json.dumps(response)
        result = await review.analyze_decision(self.root, p)
        self.assertEqual(result, {**response, "decision": "manual"})
        prompt = self.worker._complete.await_args.args[1]
        self.assertIn("不能由此推断插件会向外转发", prompt)
        self.assertIn("禁止推断实际消息数量", prompt)
        self.assertEqual(prompt.count("get_forward_msg"), 1)
        self.assertNotIn("send_message", prompt)
        self.assertNotIn("调用计数", prompt)
        for invalid in (None, True, [], "only english", "试" * 301, "链接 https://example.com", "测试\n备注", "<试>"):
            with self.subTest(suggestion=invalid), self.assertRaises(ValueError):
                review._parse_decision(json.dumps({**response, "suggestion": invalid}))

    async def test_unknown_capabilities_and_collisions_stay_manual(self):
        for names, aliases in ((["unknown_private_marker"], {}),
                               (["create_task"], {"secret_marker": "demo_secret_marker"}),
                               ([], {})):
            p = self.proposal(*names, aliases=aliases)
            result = await review.analyze_decision(self.root, p)
            self.assertEqual(result["decision"], "manual")
            self.assertNotIn("marker", self.worker._complete.await_args.args[1])

    async def test_broken_or_ambiguous_response_never_allows(self):
        p = self.proposal("create_task")
        for invalid in (None, "", False, "{}", "[]", "allow", "检查后台任务",
                        '{"decision":"deny","decision":"allow","summary":"中文"}',
                        '{"decision":"allow","summary":"中文","grant":true}',
                        '{"decision":"approve","summary":"中文"}',
                        '{"decision":"allow","summary":"内容 https://example.com"}',
                        '{"decision":"allow","summary":"内容\\n更多"}',
                        '{"decision":"allow","summary":1}', '{"decision":"allow","summary":"ok"}'):
            self.worker._complete.return_value = invalid
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                await review.analyze_decision(self.root, p)
        self.factory.return_value = None
        with self.assertRaises(ValueError):
            await review.analyze_decision(self.root, p)

    async def test_stale_proposal_rejected_even_if_worker_ignores_callback(self):
        p = self.proposal("create_task")

        async def change(*args):
            self.proposal("send_message")
            return '{"decision":"allow","summary":"未发现异常"}'

        self.worker._complete.side_effect = change
        for _ in range(2):
            with self.assertRaises(ValueError):
                await review.analyze_decision(self.root, p)
        self.worker._complete.assert_awaited_once()
