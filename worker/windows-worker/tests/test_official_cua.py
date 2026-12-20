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
        task = dict(engine="dsh", mode="app", workspace_id="@official-cua",
                    computer_use=True, goal="test")
        for role, extra in [("owner", {"mode": "background"}), ("admin", {}), ("owner", {"approval_mode": "full"}),
                            ("owner", {"edit_workspace": True}), ("owner", {"window_alias": "@native"}),
                            ("owner", {"goal": "x" * 1201}), ("owner", {"computer_use": False})]:
            with self.assertRaises(EngineError):
                await engines.run({**task, **extra}, SimpleNamespace(role=role))

    async def test_missing_official_provider_never_falls_back(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from uuid import uuid4

        with TemporaryDirectory() as folder:
            state = Path(folder)
            (state / "Computer Use").mkdir()
            engines = Engines({"dsh": {"enabled": True}}, state)
            context = SimpleNamespace(role="owner", authorized=lambda: True, task_id=str(uuid4()))
            task = dict(engine="dsh", mode="app", workspace_id="@official-cua",
                        computer_use=True, goal="test")
            with patch("fat_fish_worker.dsh.run_dsh") as run:
                with self.assertRaisesRegex(EngineError, "computer_use_unavailable"):
                    await engines.run(task, context)
                run.assert_not_awaited()

    async def test_official_cua_uses_desktop_without_model_relay(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from uuid import uuid4
        from fat_fish_worker.engines import EngineResult
        with TemporaryDirectory() as folder:
            state = Path(folder)
            # Windows can expose the temporary root under its short path.
            # Exercise two names for the same state without needing 8.3 aliases.
            (state / "nested").mkdir()
            state = state / "nested" / ".."
            cwd = state.resolve(strict=True) / "Computer Use"
            cwd.mkdir()
            engines = Engines({"dsh": {"enabled": True, "desktop": {"app_verified": True, "port": 12345}}}, state)
            context = SimpleNamespace(task_id=str(uuid4()), role="owner", live=lambda: True,
                                      authorized=lambda: True, publish=AsyncMock(return_value={}))
            with patch.object(OfficialCUA, "connect") as connect, patch(
                    "fat_fish_worker.handoff.run_desktop_dsh", new_callable=AsyncMock) as run:
                tools = OfficialCUA(context, state)
                connect.return_value.__aenter__.return_value = tools
                run.return_value = EngineResult("391", "desktop", can_continue=True)
                with self.assertRaisesRegex(EngineError, "computer_use_unavailable"):
                    await engines.run(dict(engine="dsh", mode="app", workspace_id="@official-cua",
                                           computer_use=True, goal="test"), context)
                tools.ran = True
                result = await engines.run(dict(engine="dsh", mode="app", workspace_id="@official-cua",
                                                computer_use=True, goal="test"), context)
                self.assertEqual(result["native_session_id"], "desktop")
                self.assertEqual(run.await_args.args[1], cwd)
                self.assertEqual(set(run.await_args.kwargs["cua"]), {"port", "token"})
                self.assertNotIn("edit", run.await_args.kwargs)

    async def test_tools_preserve_one_session_and_reject_unknown_methods(self):
        tools = OfficialCUA(SimpleNamespace(authorized=lambda: True), Path("."))
        tools.definitions = {"cua_run_code": {}}
        tools.rpc = AsyncMock(return_value={"content": [{"type": "text", "text": "391"}]})
        self.assertEqual(await tools.invoke("cua_run_code", {"code": "17*23"}), "391")
        self.assertTrue(tools.ran)
        with self.assertRaises(EngineError):
            await tools.invoke("shell", {})
        tools.rpc.assert_awaited_once()
        tools.rpc.return_value = {"isError": True, "content": []}
        await tools.invoke("cua_run_code", {"code": "17*23"})
        self.assertFalse(tools.ran)
