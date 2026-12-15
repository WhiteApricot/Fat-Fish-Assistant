import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from fat_fish_worker.official_cua import OfficialCUA
from fat_fish_worker.engines import EngineError, Engines


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_consent_is_explicit(self):
        context = SimpleNamespace(request=AsyncMock(return_value="2"))
        tools = OfficialCUA(context, Path("."))
        params = {"message": "Allow?", "requestedSchema": {"properties": {
            "decision": {"enum": ["No", "Once"]}}}}
        self.assertEqual((await tools.consent(params))["content"]["decision"], "Once")
        context.request.return_value = "unknown"
        self.assertEqual(await tools.consent(params), {"action": "decline"})

    async def test_only_owner_can_use_provider_and_no_extra_grants(self):
        engines = Engines({"dsh": {"enabled": True}}, Path("."))
        task = dict(engine="dsh", mode="background", workspace_id="@official-cua",
                    window_alias="@native", computer_use=True, goal="test")
        for role, extra in [("admin", {}), ("owner", {"approval_mode": "full"}),
                            ("owner", {"edit_workspace": True}), ("owner", {"window_alias": "other"})]:
            with self.assertRaises(EngineError):
                await engines.run({**task, **extra}, SimpleNamespace(role=role))

    async def test_tools_preserve_one_session_and_reject_unknown_methods(self):
        tools = OfficialCUA(SimpleNamespace(authorized=lambda: True), Path("."))
        tools.definitions = {"cua_run_code": {}}
        tools.rpc = AsyncMock(return_value={"content": [{"type": "text", "text": "391"}]})
        self.assertEqual(await tools.invoke("cua_run_code", {"code": "17*23"}), "391")
        self.assertTrue(tools.ran)
        with self.assertRaises(EngineError):
            await tools.invoke("shell", {})
        tools.rpc.assert_awaited_once()
