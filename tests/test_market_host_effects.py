"""Real install transaction with an inert plugin loader, no external actions."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_review as review, plugin_overlay, plugin_resume
from fat_fish_management.plugin_compatibility import inspect_package
from fat_fish_management.plugin_inventory import inventory


TAKEOVER = """from astrbot.api.event import filter
from astrbot.api.star import Star

class Replacement(Star):
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle(self, event):
        event.should_call_llm(True)
        await self.provider.text_chat()
"""


class HostEffects(IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = f = fixtures.Market()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.manager._pm_lock = asyncio.Lock()
        self.advice = self.enterContext(patch.object(
            review, "analyze_decision", AsyncMock(return_value={"decision": "allow", "summary": "未发现冲突。"})))

    async def test_inherent_actions_are_not_reasons_for_consent(self):
        self.f.code.write_text("""
bot.call_action("get_image", file=token)
bot.call_action("send_group_msg", group_id=gid)
bot.send_private_msg(user_id=uid)
bot.set_group_ban(group_id=gid)
bot.call_action(action="set_group_kick", group_id=gid)
bot.call_action(action, **parameters)
""")
        await self.f.install()
        self.advice.assert_not_awaited()
        row = inventory(self.f.root)["demo"]
        self.assertEqual({x["capability"] for x in row["review"]},
                         {"image_lookup", "platform_send", "moderate_group", "remove_member", "unknown_platform"})
        self.assertIn("禁言", review.installation_notice(row))
        self.assertFalse(review.needs_consent(row))

    async def test_conditional_output_filter_gets_advice_without_blocking(self):
        self.f.code.write_text("""
@filter.on_decorating_result()
async def format_result(self, event):
    result = event.get_result()
    if result and should_merge(event):
        result.chain.clear()
""")
        self.advice.return_value = {"decision": "manual", "summary": "需要检查分条行为。"}
        await self.f.install()
        await self.f.install()
        self.advice.assert_awaited_once()
        item, = review.reviews(self.f.root)
        self.assertIn("reply_filter", item["capabilities"])
        self.assertFalse(item["risk_override"])
        self.assertEqual(item["status"], "installed")

    async def test_user_may_accept_only_the_matching_risk(self):
        self.f.code.write_text("""
@filter.on_llm_request()
async def hook(self, event, request):
    request.func_tool = None
    request.system_prompt = ""
    request.contexts.clear()
""")
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        item, = review.reviews(self.f.root)
        self.assertEqual(set(item["capabilities"]), {"clear_tools", "clear_prompt", "clear_context"})
        self.assertTrue(item["risk_override"])
        self.advice.assert_awaited_once()
        args = (self.f.root, "plugin-approve", "demo", item["sha256"])
        with self.assertRaisesRegex(ValueError, "风险"):
            review.action(*args)
        with patch.object(plugin_resume, "result", lambda path: path.exists()):
            self.assertTrue(review.action(*args, accept_risk=True)["message"])
        await self.f.install()
        self.advice.assert_awaited_once()
        self.f.code.write_text(self.f.code.read_text() + "# new version")
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        with self.assertRaises(ValueError):
            review.action(*args, accept_risk=True)

    def test_distinct_effects_and_gated_handlers(self):
        for code, expected in [
            ("subprocess.run(['taskkill', target])", {"process_control"}),
            ("from astrbot.core.dashboard_assets import resolve_dashboard_dist\nfile.write_text(x)", {"dashboard_write"}),
            ("subprocess.run(['taskkill', target])\nstar_handlers_registry.clear()", {"process_control", "registry_change"}),
            ("@filter.command('demo')\nasync def f(e): e.stop_event()", set()),
            ("@filter.event_message_type(ALL)\nasync def f(e):\n if e.message_str: e.stop_event()", set()),
            ("@filter.event_message_type(ALL)\nasync def f(e): e.stop_event()", {"stop_all"}),
            ("@filter.on_llm_response()\nasync def f(e,r): r.completion_text = ''", {"clear_reply"}),
            ("@filter.on_decorating_result()\nasync def f(e): e.get_result().chain.clear()", {"clear_reply"}),
            ("asyncio.set_event_loop(loop)", {"host_loop"}),
            ("bot.call_action = custom", {"platform_hook"}),
            ("star_handlers_registry.remove(h)", {"registry_change"}),
            ("@filter.on_llm_request()\nasync def f(e,r): r.contexts.append(extra)", set()),
        ]:
            with self.subTest(code=code):
                self.f.code.write_text(code)
                row = inspect_package(self.f.package, market_review=True)
                self.assertEqual({i["capability"] for i in row["review"]}, expected)
                self.assertEqual(review.needs_consent(row), bool(expected))

    async def test_unverified_capability_or_model_denial_never_proves_l4(self):
        self.f.code.write_text("subprocess.run(['taskkill', target])")
        self.advice.return_value = {"decision": "deny", "summary": "未确认目标"}
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        item, = review.reviews(self.f.root)
        self.assertEqual(item["review_level"], "confirm")
        self.assertFalse(item["high_risk"])

    async def test_incomplete_or_irrelevant_takeover_evidence(self):
        from fat_fish_management import plugin_conflict_probe as probe
        self.f.manager.config = {"provider_settings": {"enable": True}}
        for source in (
            TAKEOVER.replace("event.should", "if event.flag: event.should"),
            TAKEOVER.replace("event.should", "return\n        event.should"),
            TAKEOVER.replace("await self.provider.text_chat()", "event.should_call_llm(False)"),
            TAKEOVER.replace("await self.provider.text_chat()", "pass\n    async def other(self): await self.provider.text_chat()"),
            TAKEOVER.replace("await self.provider.text_chat()", "yield event.request_llm(prompt='test')"),
            TAKEOVER.replace("filter.EventMessageType.ALL", "filter.EventMessageType.GROUP_MESSAGE"),
            TAKEOVER.replace("@filter.event_message_type", "@filter.command('demo')\n    @filter.event_message_type"),
        ):
            with self.subTest(source=source), patch.object(probe, "_compare") as compare:
                self.f.code.write_text(source)
                row = inspect_package(self.f.package, market_review=True)
                await probe.verify(self.f.manager, row)
                compare.assert_not_called()
                self.assertFalse(review.effects.verified_conflicts(row))
        self.f.code.write_text(TAKEOVER)
        row = inspect_package(self.f.package, market_review=True)
        for result in (RuntimeError("no host"), (0, 0), (1, 1)):
            with patch.object(probe, "_compare", AsyncMock(side_effect=[result])):
                await probe.verify(self.f.manager, row)
                self.assertFalse(review.effects.verified_conflicts(row))
                self.assertTrue(review.needs_consent(row))
        with patch.object(probe, "_compare") as compare:
            await probe.verify(self.f.manager, dict(row, adjustment="managed_service"))
            compare.assert_not_called()
        self.f.manager.config["provider_settings"]["enable"] = False
        with patch.object(probe, "_compare") as compare:
            await probe.verify(self.f.manager, row)
            compare.assert_not_called()

    async def test_pinned_native_chat_gate_when_available(self):
        from importlib.util import find_spec
        if not find_spec("astrbot"):
            self.skipTest("requires pinned AstrBot")
        from fat_fish_management.plugin_conflict_probe import _compare
        self.assertEqual(await _compare(), (1, 0))

    async def test_reject_removes_only_pending_package_and_allows_reapplication(self):
        from fat_fish_management import plugin_conflict_probe
        self.f.manager.config = {"provider_settings": {"enable": True}}
        self.enterContext(patch.object(plugin_conflict_probe, "_compare", AsyncMock(return_value=(1, 0))))
        self.f.code.write_text(TAKEOVER)
        root = self.f.root
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        item, = review.reviews(root)
        args = (root, "plugin-reject", "demo")
        staged = root / "private/market-staged" / item["sha256"]
        with self.assertRaises(ValueError):
            review.action(*args, "0" * 64)
        self.assertTrue(staged.exists())
        self.assertTrue(review.action(*args, item["sha256"])["ok"])
        self.assertFalse(staged.exists())
        self.assertEqual(review.reviews(root), [])
        with self.assertRaises(ValueError):
            review.action(root, "plugin-approve", "demo", item["sha256"], accept_risk=True)
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        with patch.object(plugin_resume, "result", lambda path: path.exists()):
            review.action(root, "plugin-approve", "demo", item["sha256"], accept_risk=True)
        with self.assertRaises(ValueError):
            review.action(*args, item["sha256"])
        self.assertTrue(staged.exists())

    async def test_l4_deny_stays_pending_until_explicit_consent_for_exact_package(self):
        from fat_fish_management import plugin_conflict_probe
        self.f.manager.config = {"provider_settings": {"enable": True}}
        self.enterContext(patch.object(plugin_conflict_probe, "_compare", AsyncMock(return_value=(1, 0))))
        self.f.code.write_text(TAKEOVER)
        with self.assertRaisesRegex(plugin_overlay.PendingReview, "建议不要安装"):
            await self.f.install()
        item, = review.reviews(self.f.root)
        self.assertTrue(item["risk_override"])
        self.assertTrue(item["high_risk"])
        self.assertEqual(item["capabilities"], ["verified_chat_loss"])
        args = (self.f.root, "plugin-approve", "demo", item["sha256"])
        with self.assertRaisesRegex(ValueError, "风险"):
            review.action(*args)
        self.assertFalse(inventory(self.f.root))
        with patch.object(plugin_resume, "result", lambda path: path.exists()):
            self.assertTrue(review.action(*args, accept_risk=True)["message"])
        await self.f.install()
        self.assertEqual(inventory(self.f.root)["demo"]["sha256"], item["sha256"])
        self.f.code.write_text(TAKEOVER + "\n# new version")
        with self.assertRaises(plugin_overlay.PendingReview):
            await self.f.install()
        with self.assertRaises(ValueError):
            review.action(*args, accept_risk=True)
        self.assertEqual(inventory(self.f.root)["demo"]["sha256"], item["sha256"])

        update, = [x for x in review.reviews(self.f.root) if x["status"] == "pending"]
        review.action(self.f.root, "plugin-reject", "demo", update["sha256"])
        remaining, = review.reviews(self.f.root)
        self.assertEqual((remaining["status"], remaining["sha256"]), ("installed", item["sha256"]))

    async def test_link_parser_offers_proven_route_while_preserving_default(self):
        self.f.code.write_text("""
@filter.event_message_type(ALL)
async def parse(self, event):
    url = extract_link(event)
    if url:
        event.stop_event()
""")
        receipt = {}
        await fixtures.simulate_native(self.f.manager, staged=self.f.package, receipt=receipt)
        self.assertIn("智能分流", receipt["ffa_notice"])
        item, = review.reviews(self.f.root)
        self.assertTrue(item["link_dialog_available"])
        self.assertFalse(item["link_dialog_enabled"])
        self.advice.assert_not_awaited()
