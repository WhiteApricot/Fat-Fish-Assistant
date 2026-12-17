"""Declarative compatibility suggestions require host evidence and never approve."""
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_market_transaction as fixtures
from fat_fish_management import plugin_review as review
from fat_fish_management.plugin_adapter_plan import plan_adaptation


class PlanTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.Market()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        self.worker = AsyncMock()
        factory = patch("fat_fish.external_platform.dsh_launcher.configured_dsh", return_value=self.worker)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def request(self, reason, aliases=None):
        row = dict(name="private_plugin", version="1", host="fixture", sha256="1"*64,
                   review=[], aliases=aliases or {})
        review.remember(self.root, row)
        p = review.overlay.draft(self.root, row)
        evidence = {key: p[key] for key in ("plugin", "sha256", "release", "astrbot", "aliases")}
        evidence.update(native="pass", managed=reason, native_settings="insufficient")
        return p, evidence

    async def test_select_one_available_option_without_installation(self):
        for reason, name in (("command_conflict", "command_alias"), ("stale_receipt", "respect_native_name"),
                             ("managed_storage", "data_directory")):
            aliases = {"private_key": "private_key2"} if reason == "command_conflict" else {}
            p, evidence = self.request(reason, aliases)
            response = dict(decision="adapt", patches=[name], summary="建议调整")
            self.worker._complete.return_value = json.dumps(response)
            self.assertEqual(await plan_adaptation(self.root, p, evidence, allowed=[name]), response)
            self.assertNotIn("private_", self.worker._complete.await_args.args[1])
            self.assertFalse(review.overlay.approval_path(self.root, review._as_row(p)).exists())

    async def test_native_or_ambiguous_conflicts_never_ask_model(self):
        p, e = self.request("managed_storage")
        for field, invalid in (("native", "conflict"), ("native", "unknown"), ("managed", "unknown"),
                               ("native_settings", "sufficient"), ("plugin", "different"),
                               ("release", "changed"), ("astrbot", "other"), ("sha256", "2"*64),
                               ("aliases", {"x": "x1"}), ("script", "run")):
            decision = await plan_adaptation(self.root, p, dict(e, **{field: invalid}))
            self.assertEqual(decision["decision"], "manual")
            self.assertEqual(decision["patches"], [])
        for allowed in ([], ["command_alias"], ["data_directory", "exec"]):
            self.assertEqual((await plan_adaptation(self.root, p, e, allowed=allowed))["patches"], [])
        for reason, aliases in (("command_conflict", {}), ("command_conflict", {"x": "unsafe"}),
                                ("schema_options", {"x": "x1"})):
            p, e = self.request(reason, aliases)
            self.assertEqual((await plan_adaptation(self.root, p, e))["patches"], [])
        self.factory.assert_not_called()

    async def test_reject_out_of_scope_model_output(self):
        p, e = self.request("managed_storage")
        valid = dict(decision="adapt", patches=["data_directory"], summary="建议调整")
        for invalid in (None, "{}", '{"decision":"manual","decision":"adapt","patches":["data_directory"],"summary":"说明"}',
                        json.dumps(dict(valid, patches=["command_alias"])), json.dumps(dict(valid, script="run")),
                        json.dumps(dict(valid, patches=["data_directory", "exec"])),
                        json.dumps(dict(valid, summary="请发送 /confirm")), json.dumps(dict(valid, decision="manual"))):
            self.worker._complete.return_value = invalid
            self.assertEqual((await plan_adaptation(self.root, p, e))["patches"], [])

    async def test_change_in_flight_cancels_selection(self):
        p, e = self.request("managed_storage")

        async def change(*args):
            self.request("command_conflict", {"x": "x1"})
            return '{"decision":"adapt","patches":["data_directory"],"summary":"目录调整"}'

        self.worker._complete.side_effect = change
        self.assertEqual((await plan_adaptation(self.root, p, e))["patches"], [])
