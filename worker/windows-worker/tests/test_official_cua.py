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

    async def test_localized_application_consent_keeps_exact_wire_choices(self):
        context = SimpleNamespace(request=AsyncMock())
        tools = OfficialCUA(context, Path("."))
        labels = ["Allow for this session", "Deny", "Always allow", "Always deny"]
        message = ("Allow computer use to launch if needed, read, capture, and control 计算器?\n\n"
                   "Once allowed, the agent can view and operate this app. "
                   "You can manage app permissions anytime in plugin settings.")
        params = {"message": message, "requestedSchema": {"properties": {"decision": {"enum": labels}}}}
        for index, label in enumerate(labels, 1):
            context.request.return_value = str(index)
            result = await tools.consent(params)
            self.assertEqual(result, {"action": "accept", "content": {"decision": label}})
            prompt = context.request.await_args.args[1]["prompt"]
            self.assertIn("读取、截屏并操作「计算器」", prompt)
            self.assertIn("本次任务的临时配置", prompt)
            self.assertIn("1. 本会话允许\n2. 拒绝\n3. 始终允许\n4. 始终拒绝", prompt)
        context.request.return_value = "1"
        await tools.consent(dict(params, message=message + " Extra terms."))
        prompt = context.request.await_args.args[1]["prompt"]
        self.assertIn(message + " Extra terms.", prompt)
        self.assertIn("3. Always allow", prompt)
        labels.reverse()
        self.assertEqual((await tools.consent(params))["content"]["decision"], "Always deny")
        self.assertIn("1. Always deny", context.request.await_args.args[1]["prompt"])

    async def test_session_application_and_input_consent(self):
        context = SimpleNamespace(request=AsyncMock(return_value="2"))
        tools = OfficialCUA(context, Path("."))
        forms = [
            ("Allow computer use to launch if needed, read, capture, and control App?\n\n"
             "Once allowed, the agent can view and operate this app for this session.", "「App」"),
            ("Allow the agent to directly control your keyboard and mouse?\n\n"
             "Once allowed, the agent can send keystrokes and move or click the mouse, which may interrupt "
             "what you are doing. This permission applies only to this session and expires when you close "
             "the session or restart DeepSeek Harness.", "可能会打断你当前的操作"),
        ]
        for message, expected in forms:
            params = {"message": message, "requestedSchema": {"properties": {
                "decision": {"enum": ["Allow for this session", "Deny"]}}}}
            self.assertEqual((await tools.consent(params))["content"]["decision"], "Deny")
            prompt = context.request.await_args.args[1]["prompt"]
            self.assertIn(expected, prompt)
            self.assertIn("1. 本会话允许\n2. 拒绝", prompt)
            self.assertNotIn("始终", prompt)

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
