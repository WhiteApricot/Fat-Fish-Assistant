"""Review decisions bind to the actual package and never execute its code."""
import test_market_transaction as fixtures
from unittest.mock import AsyncMock, patch
import unittest

from fat_fish_management import plugin_review as review, plugin_transaction as market


class DesktopReview(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        self.code = fixture.code
        self.package = fixture.package

    def request(self, command=False):
        self.code.write_text("@filter.command('same')\ndef f(): pass" if command else
                             "asyncio.create_task(work())\nraise AssertionError('must never run')")
        row = market.inspect_package(self.package, reserved=market.CommandSnapshot({"same"}))
        with self.assertRaises(ValueError):
            market.plugin_overlay.request_review(self.root, row)
        if command:
            path = review._path(self.root, row["name"])
            review.atomic_json(path, {**review._request(self.root, row["name"], row["sha256"]),
                                      "adapter_plan": {"decision": "adapt", "patches": ["command_alias"]}})
        return row

    def test_reject_cannot_remove_an_ordinary_request(self):
        row = self.request()
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-reject", "demo", row["sha256"])
        self.assertTrue(review._path(self.root, "demo").is_file())

    def test_installed_without_approval_reanalyzes_current_request_only(self):
        row = self.request()
        market.save(self.root, {"demo": row})
        self.assertTrue(review.reviews(self.root)[0]["can_analyze"])
        decision = dict(decision="manual", summary="插件会定时检查新消息",
                        approval="批准后会安装插件并开始检查", suggestion="不需要通知时可以停用本插件")
        with patch.object(review, "analyze_decision", new=AsyncMock(return_value=decision)):
            review.action(self.root, "plugin-analyze", "demo", row["sha256"])
        item, = review.reviews(self.root)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["approval_summary"], decision["approval"])
        with self.assertRaises(ValueError):
            market.plugin_overlay.require_review(self.root, row)

    def test_analysis_is_advisory_and_redacted(self):
        row = self.request()
        worker = AsyncMock()
        worker._complete.return_value = '{"decision":"allow","summary":"检查任务是否可以停止"}'
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=worker):
            review.action(self.root, "plugin-analyze", "demo", row["sha256"])
        prompt = worker._complete.await_args.args[1]
        self.assertIn("create_task", prompt)
        for forbidden in ("demo", "must never run", "main.py", str(self.root)):
            self.assertNotIn(forbidden, prompt)
        item, = review.reviews(self.root)
        self.assertEqual(item["analysis"], "检查任务是否可以停止")
        self.assertEqual(item["status"], "pending")
        with self.assertRaises(ValueError):
            market.plugin_overlay.require_review(self.root, row)

    def test_suggestion_is_display_only_and_replaced_on_reanalysis(self):
        row = self.request()
        worker = AsyncMock()
        with patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=worker):
            worker._complete.return_value = '{"decision":"allow","summary":"后台任务","suggestion":"建议批准并授权"}'
            review.action(self.root, "plugin-analyze", "demo", row["sha256"])
            item, = review.reviews(self.root)
            self.assertEqual(item["suggestion"], "建议批准并授权")
            self.assertEqual(item["capabilities"], ["create_task"])
            self.assertEqual(item["status"], "pending")
            self.assertFalse(review._tools_file(self.root).exists())
            worker._complete.return_value = '{"decision":"manual","summary":"待核对"}'
            review.action(self.root, "plugin-analyze", "demo", row["sha256"])
            self.assertFalse(review.reviews(self.root)[0].get("suggestion"))

    def test_release_digest_and_package_change(self):
        row = self.request()
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-approve", "demo", "f" * 64)
        second = self.request(True)
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-approve", "demo", row["sha256"])
        (self.root / "release/payload-manifest.json").write_text("[1]")
        self.assertEqual(review.reviews(self.root), [])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-approve", "demo", second["sha256"], True)

    def test_owner_tools_are_explicit_and_bound_to_version_and_private_chat(self):
        from fat_fish.permissions.native_plugins import load_grants
        from fat_fish.communication.model import Conversation, ChatKind, ProviderId

        self.code.write_text("@llm_tool(name='forecast')\ndef forecast(): pass")
        row = market.inspect_package(self.package)
        self.assertEqual(row["tools"], ["forecast"])
        market.save(self.root, {"demo": row})
        path = self.root / "private/ffa-native-plugins.json"
        qq = ProviderId("qq", "test")
        room = Conversation(qq, "bot", ChatKind.PRIVATE, "31", "31")
        group = Conversation(qq, "bot", ChatKind.GROUP, "7", "7")
        self.assertNotIn("tools", load_grants(path, room, True)["demo"])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-tools-on", "demo", "0" * 64)
        review.action(self.root, "plugin-tools-on", "demo", row["sha256"])
        self.assertTrue(review.reviews(self.root)[0]["owner_tools"])
        self.assertEqual(load_grants(path, room, True)["demo"]["tools"], ["forecast"])
        self.assertNotIn("tools", load_grants(path, room)["demo"])
        self.assertNotIn("tools", load_grants(path, group, True)["demo"])
        market.save(self.root, {"demo": dict(row, sha256="0"*64)})
        self.assertNotIn("tools", load_grants(path, room, True)["demo"])
        market.save(self.root, {"demo": row})
        review.action(self.root, "plugin-tools-off", "demo", row["sha256"])
        self.assertNotIn("tools", load_grants(path, room, True)["demo"])

    def test_global_tools_follow_admission_without_elevating_roles(self):
        from fat_fish.permissions.native_plugins import load_grants
        from fat_fish.communication.model import Conversation, ChatKind, ProviderId

        self.code.write_text("@llm_tool(name='forecast')\ndef forecast(): pass")
        row = market.inspect_package(self.package)
        market.save(self.root, {"demo": row})
        digest = row["sha256"]
        path = self.root / "private/ffa-native-plugins.json"
        rooms = [Conversation(ProviderId(platform, "test"), "bot", kind, "7", "7")
                 for platform in ("qq", "lark") for kind in (ChatKind.PRIVATE, ChatKind.GROUP)]

        def scope():
            return review.reviews(self.root)[0]["tool_scope"]

        self.assertEqual(scope(), "off")
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-tools-global", "demo", "0" * 64)
        review.action(self.root, "plugin-tools-global", "demo", digest)
        self.assertEqual(scope(), "global")
        for room in rooms:
            grant = load_grants(path, room)["demo"]
            self.assertEqual(grant["tools"], ["forecast"])
            self.assertNotIn("admin", grant)
            self.assertNotIn("participate", grant)
        review.atomic_json(path, {"plugins": {"demo": []}})
        self.assertNotIn("demo", load_grants(path, rooms[0]))
        path.unlink()
        market.save(self.root, {"demo": dict(row, sha256="0" * 64)})
        self.assertEqual(scope(), "off")
        self.assertNotIn("tools", load_grants(path, rooms[0], True)["demo"])
        market.save(self.root, {"demo": row})
        review.action(self.root, "plugin-tools-on", "demo", digest)
        self.assertEqual(scope(), "owner")
        for room in rooms:
            self.assertNotIn("tools", load_grants(path, room)["demo"])
        review.action(self.root, "plugin-tools-global", "demo", digest)
        review.action(self.root, "plugin-tools-off", "demo", digest)
        self.assertEqual(scope(), "off")
        self.assertNotIn("tools", load_grants(path, rooms[0], True)["demo"])

    def test_runtime_tool_consent_bound_to_exact_list(self):
        from fat_fish_management.plugin_resume import _publish_tools
        from fat_fish.permissions.native_plugins import load_grants
        from fat_fish.communication.model import Conversation, ChatKind, ProviderId

        self.code.write_text("version = 3")
        row = market.inspect_package(self.package)
        market.save(self.root, {"demo": row})
        path = self.root / "private/ffa-native-plugins.json"
        room = Conversation(ProviderId("lark", "test"), "bot", ChatKind.PRIVATE, "7", "7")
        _publish_tools(self.root, {"demo": ["sample"]})
        item, = review.reviews(self.root)
        self.assertEqual(item["tools"], ["sample"])
        self.assertNotIn("tools", load_grants(path, room, True)["demo"])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-tools-on", "demo", row["sha256"])
        for mode in ("on", "global"):
            review.action(self.root, "plugin-tools-" + mode, "demo", row["sha256"],
                          tool_sha256=item["tool_sha256"])
            self.assertEqual(load_grants(path, room, True)["demo"]["tools"], ["sample"])
            self.assertEqual("tools" in load_grants(path, room)["demo"], mode == "global")
        _publish_tools(self.root, {"demo": ["sample", "second"]})
        self.assertNotIn("tools", load_grants(path, room, True)["demo"])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-tools-global", "demo", row["sha256"],
                          tool_sha256=item["tool_sha256"])
        _publish_tools(self.root, {"demo": ["sample"]})
        self.assertEqual(review.reviews(self.root)[0]["tool_scope"], "off")

    def test_alias_and_revoke(self):
        row = self.request(True)
        digest = row["sha256"]
        item, = review.reviews(self.root)
        self.assertEqual(item["adaptations"], ["same → same1"])
        with self.assertRaises(ValueError):
            review.action(self.root, "plugin-approve", "demo", digest)
        review.action(self.root, "plugin-approve", "demo", digest, True)
        market.plugin_overlay.require_review(self.root, row)
        self.assertEqual(review.reviews(self.root)[0]["status"], "approved")
        review.action(self.root, "plugin-revoke", "demo", digest)
        self.assertEqual(review.reviews(self.root), [])
        with self.assertRaises(ValueError):
            market.plugin_overlay.require_review(self.root, row)

    def test_stale_installed_version_and_pending_upgrade_are_independent(self):
        old = self.request()
        review.action(self.root, "plugin-approve", "demo", old["sha256"])
        market.save(self.root, {"demo": old})
        new = self.request(True)
        self.assertEqual([r["status"] for r in review.reviews(self.root)], ["pending", "installed"])
        review.action(self.root, "plugin-approve", "demo", new["sha256"], True)
        review.action(self.root, "plugin-revoke", "demo", new["sha256"])
        market.plugin_overlay.require_review(self.root, old)
        self.assertEqual(review.reviews(self.root)[0]["status"], "installed")
        (self.root / "private/RUNNING").write_text("1")
        with patch("fat_fish_management.manage.process", return_value=None), self.assertRaises(ValueError):
            review.action(self.root, "plugin-revoke", "demo", old["sha256"])


    def test_upgrade_checks_target_before_switch_and_reports_missing_review(self):
        from fat_fish_management import manage
        row = self.request()
        review.action(self.root, "plugin-approve", "demo", row["sha256"])
        market.save(self.root, {"demo": row})
        target = self.root / "target"
        target.mkdir()
        (target / "payload-manifest.json").write_text("[1]")
        (target / "release.json").write_text('{"schema":1}')
        self.assertEqual(review.required_reviews(self.root, self.root / "release"), [])
        self.assertEqual(review.required_reviews(self.root, target), ["demo"])
        before = (self.root / "instance.json").read_bytes()
        with patch.object(manage, "verify_release"), patch.object(manage, "release_uses_living_memory", return_value=False):
            with self.assertRaisesRegex(ValueError, "demo"):
                manage.activate(self.root, target)
        self.assertEqual(before, (self.root / "instance.json").read_bytes())
        self.assertFalse((self.root / "private/upgrade-journal.json").exists())
        (self.root / "release/payload-manifest.json").write_text("[1]")
        item, = review.reviews(self.root)
        self.assertEqual(item["status"], "pending")
        self.assertFalse(item["can_approve"])
        self.assertFalse(item["can_analyze"])
        with patch.object(review, "analyze_decision") as analyze:
            with self.assertRaises(ValueError):
                review.action(self.root, "plugin-analyze", "demo", row["sha256"])
            analyze.assert_not_called()
        self.assertTrue(item["can_revoke"])
        review.remember(self.root, row)
        item, = review.reviews(self.root)
        self.assertTrue(item["can_approve"])
        self.assertEqual(item["status"], "pending")
