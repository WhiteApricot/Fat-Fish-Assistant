"""T07/T08: validate host-owned tools against approved plugin instances."""
import asyncio
from copy import copy
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.commands.native_tools import begin_request, finalize_request
from fat_fish.permissions.native_plugins import origin


@unittest.skipUnless(find_spec("astrbot"), "Requires pinned AstrBot")
class PluginToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from astrbot.core.agent.tool import FunctionTool
        from astrbot.core.provider.func_tool_manager import FunctionToolManager
        from astrbot.core.star.star_handler import star_map
        from test_communication import NativeEvent

        self.raw = FunctionTool(name="sample", description="read sample", parameters={},
                                handler_module_path="sample.main", handler=AsyncMock(return_value="ok"))
        self.manager = object.__new__(FunctionToolManager)
        self.manager.func_list = [self.raw]
        self.manager._check_tool_permission = AsyncMock(return_value=None)
        self.context = SimpleNamespace(get_llm_tool_manager=lambda: self.manager)
        self.access = {"sample_plugin": {"tools": ["sample"]}}
        self.event = NativeEvent()
        self.event.role = "member"
        self.event.is_admin = lambda: self.event.role == "admin"
        self.event.set_extra("_ffa_platform_admission", SimpleNamespace(role=1))
        self.event.set_extra("_ffa_native_grants", lambda: self.access)
        self.allowed = lambda: True
        self.event.set_extra("_ffa_platform_authorize", self.allowed)
        self.plugin = SimpleNamespace(name="sample_plugin", activated=True)
        registry = patch.dict(star_map, {"sample.main": self.plugin})
        registry.start()
        self.addCleanup(registry.stop)
        self.req = SimpleNamespace(func_tool=self.manager.get_full_tool_set())

    async def test_late_merge_keeps_only_current_guarded_instance(self):
        from astrbot.core.agent.tool import FunctionTool

        with origin(self.event, self.allowed):
            await begin_request(self.context, self.event, self.req)
            self.manager.func_list.append(FunctionTool(name="late", description="late", parameters={}))
            self.req.func_tool.merge(self.manager.get_full_tool_set())
            await finalize_request(self.event, self.req)
            self.assertEqual(list(self.req.func_tool.names()), ["sample"])
            tool, check = self.event.get_extra("_ffa_native_tools")["sample"]
            self.assertIs(tool, self.req.func_tool.get_tool("sample"))
            self.assertTrue(check())
            call_context = SimpleNamespace(context=SimpleNamespace(event=self.event))
            self.assertEqual(await tool.call(call_context), "ok")
            self.assertEqual(self.manager._check_tool_permission.await_count, 2)
            self.manager._check_tool_permission.assert_awaited_with("sample", call_context)
            self.raw.handler.assert_awaited_once_with(self.event)
            self.access.clear()
            self.assertFalse(check())
        self.assertFalse(check())

    async def test_disabled_reloaded_or_replaced(self):
        for action in ("disable", "reload", "replace", "material", "withdraw"):
            with self.subTest(action=action), origin(self.event, self.allowed):
                self.plugin.activated = True
                self.manager.func_list = [self.raw]
                self.event.set_extra("_ffa_material", False)
                self.req.func_tool = self.manager.get_full_tool_set()
                await begin_request(self.context, self.event, self.req)
                if action == "disable":
                    self.plugin.activated = False
                elif action == "reload":
                    self.manager.func_list = [copy(self.raw)]
                elif action == "replace":
                    self.req.func_tool.add_tool(copy(self.raw))
                elif action == "material":
                    self.event.set_extra("_ffa_material", True)
                else:
                    self.access.clear()
                await finalize_request(self.event, self.req)
                self.assertIsNone(self.req.func_tool)

    async def test_origin_copy_and_missing_grant(self):
        with self.assertRaises(asyncio.CancelledError):
            await begin_request(self.context, self.event, self.req)
        with origin(self.event, self.allowed):
            self.access.clear()
            self.req.func_tool = self.manager.get_full_tool_set()
            await begin_request(self.context, self.event, self.req)
            self.req.func_tool = self.manager.get_full_tool_set()
            await finalize_request(self.event, self.req)
            self.assertIsNone(self.req.func_tool)
        with self.assertRaises(asyncio.CancelledError):
            await finalize_request(self.event, self.req)

    async def test_background_generation_has_no_tool_capabilities(self):
        self.event.extra.clear()
        for platform in ("aiocqhttp", "lark"):
            self.event.platform = platform
            self.req.func_tool = self.manager.get_full_tool_set()
            await finalize_request(self.event, self.req)
            self.assertIsNone(self.req.func_tool)

    async def test_global_tool_downgrade_invalidates_group_binding(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import json
        from fat_fish.communication.model import Conversation, ChatKind, ProviderId
        from fat_fish.permissions.native_plugins import load_grants

        room = Conversation(ProviderId("qq", "test"), "bot", ChatKind.GROUP, "7", "7")
        digest = "a" * 64
        with TemporaryDirectory() as folder, origin(self.event, self.allowed):
            path = Path(folder) / "ffa-native-plugins.json"
            path.with_name("plugin-inventory.json").write_text(json.dumps({"schema": 1, "plugins": {
                "sample_plugin": {"sha256": digest, "tools": ["sample"]}}}))
            tools = path.with_name("plugin-owner-tools.json")
            tools.write_text(json.dumps({"sample_plugin": {"scope": "global", "sha256": digest}}))
            self.event.set_extra("_ffa_native_grants", lambda: load_grants(path, room))
            await begin_request(self.context, self.event, self.req)
            check = self.event.get_extra("_ffa_native_tools")["sample"][1]
            self.assertTrue(check())
            tools.write_text(json.dumps({"sample_plugin": digest}))
            self.assertFalse(check())
            await finalize_request(self.event, self.req)
            self.assertIsNone(self.req.func_tool)

    async def test_runtime_catalog_rejects_ambiguous_origins_and_live_changes(self):
        from fat_fish.permissions.plugin_tools import runtime_tools
        module = "data.plugins.sample_plugin.main"
        self.raw.handler_module_path = module
        self.raw.handler.__module__ = "data.plugins.foreign.main"
        registry = {module: self.plugin}
        self.assertFalse(runtime_tools(self.manager, registry))
        self.raw.handler.__module__ = "data.plugins.sample_plugin.feature"
        self.assertEqual(runtime_tools(self.manager, registry), {"sample_plugin": ["sample"]})
        self.manager.func_list.append(object())
        self.assertEqual(runtime_tools(self.manager, registry), {"sample_plugin": ["sample"]})
        self.manager.func_list.pop()
        self.manager.func_list.append(copy(self.raw))
        self.assertFalse(runtime_tools(self.manager, registry))
        self.manager.func_list.pop()
        self.access["sample_plugin"]["runtime_catalog"] = "approved"
        from astrbot.core.star.star_handler import star_map
        with patch.dict(star_map, registry), origin(self.event, self.allowed):
            await begin_request(self.context, self.event, self.req)
            check = self.event.get_extra("_ffa_native_tools")["sample"][1]
            self.assertTrue(check())
            extra = copy(self.raw)
            extra.name = "new_runtime_tool"
            self.manager.func_list.append(extra)
            self.assertFalse(check())

    async def test_real_dispatch_permissions_and_revoke(self):
        import inspect
        from astrbot.core import astr_main_agent
        from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
        from astrbot.core.pipeline import context_utils
        from astrbot.core.provider.entities import ProviderRequest
        from astrbot.core.provider.func_tool_manager import FunctionToolManager
        from astrbot.core.star.star_handler import EventType
        from fat_fish.commands.agent_tool import install_native_tool_boundary
        from plugins.fat_fish_core.main import FatFishGuard

        if "finalize_request" not in inspect.getsource(context_utils.call_event_hook):
            self.skipTest("Requires candidate host")
        mock_guard = object.__new__(FatFishGuard)
        mock_guard.context = self.context
        event = self.event
        event.plugins_name = ["fat_fish_core", "sample_plugin"]
        event.trace = SimpleNamespace(record=Mock())
        event.is_stopped = lambda: False
        event.set_extra("_ffa_native_selected", ["sample_plugin"])
        self.manager._check_tool_permission = FunctionToolManager._check_tool_permission.__get__(self.manager)
        self.access["sample_plugin"]["admin"] = True
        run = SimpleNamespace(context=SimpleNamespace(event=event), tool_call_timeout=3)
        seen = []

        async def sample(current):
            seen.append(current.role)
            return "sample ok"

        async def merge(current, request):
            request.func_tool = self.manager.get_full_tool_set()

        def subscriptions(kind, **kwargs):
            if kind != EventType.OnLLMRequestEvent:
                return []
            return [SimpleNamespace(handler_module_path="probe", handler_name=f.__name__,
                                    handler_full_name=f"probe.{f.__name__}", event_type=kind, handler=f)
                    for f in (mock_guard.enable_durable_memory, merge)]

        self.raw.handler = sample
        with origin(event, self.allowed), patch.object(
                context_utils.star_handlers_registry, "get_handlers_by_event_type", side_effect=subscriptions
        ), patch("astrbot.core.provider.func_tool_manager.sp.global_get",
                 AsyncMock(return_value={"_default": {"sample": "admin"}})):
            restore = install_native_tool_boundary()
            try:
                for role, grant, expected in [(1, True, False), (3, False, False), (3, True, True)]:
                    event.get_extra("_ffa_platform_admission").role = role
                    self.access["sample_plugin"]["admin"] = grant
                    req = ProviderRequest(prompt="sample", func_tool=self.manager.get_full_tool_set())
                    self.assertFalse(await context_utils.call_event_hook(event, EventType.OnLLMRequestEvent, req))
                    self.assertEqual(bool(req.func_tool), expected)
                    self.assertEqual(event.role, "member")
                tool = req.func_tool.get_tool("sample")
                hooks = astr_main_agent.MAIN_AGENT_HOOKS
                await hooks.on_tool_start(run, tool, {})
                results = [r async for r in FunctionToolExecutor.execute(tool, run)]
                self.assertIn("sample ok", str(results))
                self.assertEqual(seen, ["admin"])
                self.assertEqual(event.role, "member")
                await hooks.on_tool_start(run, tool, {})
                self.access.clear()
                results = [r async for r in FunctionToolExecutor.execute(tool, run)]
                self.assertTrue(results[0].isError)
                self.assertEqual(seen, ["admin"])
            finally:
                restore()
