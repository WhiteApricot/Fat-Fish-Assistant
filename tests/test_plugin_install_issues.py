"""Proactive install issues use automatic source analysis and separate activation."""
import asyncio
import unittest
import json
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_feedback as feedback
from fat_fish_management import plugin_features as features
from fat_fish_management import plugin_review as review
from fat_fish_management import plugin_transaction as market


class ProactiveIssues(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = f = fixtures.Market()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.manager._pm_lock = asyncio.Lock()
        f.code.write_text(
            "@filter.command('hello')\n"
            "async def reply(event):\n"
            "    yield event.plain_result('请使用 /hello 查看结果')\n")
        self.worker = AsyncMock()
        self.enterContext(patch(
            "fat_fish.external_platform.dsh_launcher.configured_dsh",
            return_value=self.worker))

    async def install_with_alias(self):
        with patch.object(market, "_reserved_names", return_value=market.CommandSnapshot({"hello"})), \
             patch.object(review, "analyze_decision") as analyze:
            await self.f.install()
            analyze.assert_not_awaited()
        item, = review.reviews(self.f.root)
        self.assertEqual(item["status"], "installed")
        return item

    async def test_stale_help_auto_audit_waits_for_apply(self):
        proposal = dict(
            status="proposal", summary="只修正提示文字中的旧指令。",
            impact="把提示里的旧指令改成新指令，其他回复不变。",
            handler="reply", phase="output",
            code='def adapt(text):\n    return text.replace("/hello ", "/hello1 ")',
            tests=[{"input": "请使用 /hello 查看结果", "expected": "请使用 /hello1 查看结果"},
                   {"input": "其他说明", "expected": "其他说明"}])
        self.worker._complete.return_value = json.dumps(proposal)
        item = await self.install_with_alias()
        digest = item["sha256"]
        self.worker._complete.assert_awaited_once()
        prompt = self.worker._complete.await_args.args[1]
        self.assertIn("请使用 /hello", prompt)
        self.assertIn("hello1", prompt)
        state = feedback.state(self.f.root, market.inventory(self.f.root)["demo"])
        self.assertEqual(state["status"], "proposal")
        self.assertIsNone(feedback.active_adapter(self.f.root, market.inventory(self.f.root)["demo"]))
        feedback.decide(self.f.root, "demo", digest, state["id"], "apply")
        row = market.inventory(self.f.root)["demo"]
        active = feedback.active_adapter(self.f.root, row)
        self.assertEqual(active["handler"], "reply")
        feedback.decide(self.f.root, "demo", digest, feedback.state(self.f.root, row)["id"], "dismiss")
        self.assertIsNone(feedback.active_adapter(self.f.root, row))

    async def test_multiple_help_locations_validated_and_approved_together(self):
        self.f.code.write_text(self.f.code.read_text() + (
            "@filter.command('lobby')\n"
            "async def lobby(event):\n"
            "    yield event.plain_result('使用 /hello 进入大厅')\n"))
        self.worker._complete.return_value = json.dumps(dict(
            status="proposal", summary="更正提示。", impact="仅改提示文字。",
            handler="reply", phase="output",
            code='def adapt(text):\n    return text.replace("/hello ", "/hello1 ")',
            tests=[{"input": "/hello action", "expected": "/hello1 action"},
                   {"input": "其他说明", "expected": "其他说明"}]))
        await self.install_with_alias()
        row = market.inventory(self.f.root)["demo"]
        impact = feedback.state(self.f.root, row)["impact"]
        self.assertIn("调整 2 个回复入口", impact)
        self.assertIsNone(feedback.active_adapter(self.f.root, row))
        state = feedback.state(self.f.root, row)
        feedback.decide(self.f.root, "demo", row["sha256"], state["id"], "apply")
        plans = feedback.active_adapter(self.f.root, row)["adapters"]
        self.assertEqual({p["handler"] for p in plans}, {"reply", "lobby"})
        feedback.decide(self.f.root, "demo", row["sha256"], feedback.state(self.f.root, row)["id"], "dismiss")
        self.assertIsNone(feedback.active_adapter(self.f.root, row))
        self.assertIn("/hello 改为 /hello1", impact)

    async def test_self_consistent_examples_cannot_replace_real_reply(self):
        wrong = dict(
            status="proposal", summary="更正提示。", impact="改提示文字。",
            handler="reply", phase="output",
            code='def adapt(text):\n    return text.replace("/other ", "/other1 ")',
            tests=[{"input": "/other action", "expected": "/other1 action"},
                   {"input": "其他说明", "expected": "其他说明"}])
        self.worker._complete.return_value = json.dumps(wrong)
        await self.install_with_alias()
        row = market.inventory(self.f.root)["demo"]
        self.assertEqual(feedback.state(self.f.root, row)["status"], "source")
        self.assertIsNone(feedback.active_adapter(self.f.root, row))
        self.assertEqual(self.worker._complete.await_count, 2)

    async def test_model_assertion_does_not_replace_isolated_verification(self):
        bad = dict(
            status="proposal", summary="只修正旧指令提示。", impact="仅改提示文字。",
            handler="reply", phase="output",
            code='def adapt(text):\n    return text.replace("/hello", "/hello1")',
            tests=[{"input": "请使用 /hello 查看结果", "expected": "并未改动"},
                   {"input": "其他说明", "expected": "其他说明"}])
        self.worker._complete.side_effect = [json.dumps(bad), json.dumps(bad)]
        await self.install_with_alias()
        row = market.inventory(self.f.root)["demo"]
        self.assertEqual(feedback.state(self.f.root, row)["status"], "source")
        self.assertIsNone(feedback.active_adapter(self.f.root, row))
        self.assertEqual(self.worker._complete.await_count, 2)

    async def test_no_single_plugin_symptom_warning_remains(self):
        notes = features.warnings({"intercept": [], "bili": []})
        joined = "\n".join(notes)
        self.assertNotIn("视频卡片", joined)
        self.assertNotIn("智能分流", joined)


class RemovedSourceBackdoor(unittest.IsolatedAsyncioTestCase):
    async def test_source_adapt_action_never_calls_model(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch("fat_fish.external_platform.dsh_launcher.configured_dsh") as launcher:
            with self.assertRaises(ValueError):
                review.action(Path(folder), "plugin-adapt", "demo", "f" * 64, source_id="f" * 64)
            launcher.assert_not_called()
