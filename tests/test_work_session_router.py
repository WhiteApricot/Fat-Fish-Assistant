import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fat_fish.work.commands import _route_agent, agent_parameters, direct


CLASSIFIER = "fat_fish.commands.contextual_intent.classify_scoped_intent"


class SessionAndProjectRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_actions_cannot_create_agent_sessions(self):
        for action, label in (("capture", "截图无需"), ("desktop", "computer --native")):
            params = agent_parameters(["dsh", "editor", "执行"])
            with self.assertRaisesRegex(ValueError, label):
                await _route_agent(None, None, None, params, original_text="执行", intent={"action": action})

    async def test_placeholder_cannot_launch_natural_agent_task(self):
        params = agent_parameters(["dsh", "-", "执行"], natural=True)
        with self.assertRaisesRegex(ValueError, "工作区别名"):
            await _route_agent(None, None, None, params, original_text="执行", intent={"action": "new"})

    async def test_unavailable_and_invalid_model_decisions_cannot_resume(self):
        from fat_fish.work.session_router import session_intent
        text = "请让刚才的应用查一下最新进度"
        for decision in (None, {"action": "resume", "workspace": "invented"},
                         {"action": "resume", "segments": True}, {"action": "resume", "goal": "other"},
                         {"action": "resume", "task": "12345678"}):
            with patch(CLASSIFIER, return_value=decision):
                self.assertIsNone(await session_intent(None, None, text))
        for intent in (None, {"action": "chat"}, {"action": "clarify"}):
            with self.assertRaisesRegex(ValueError, "新开还是接续"):
                await _route_agent(None, None, SimpleNamespace(reply_to=None), agent_parameters(["dsh", "lab", text]),
                                   original_text=text, intent=intent)

    async def test_schema_and_context_are_limited_to_current_request(self):
        from fat_fish.work.session_router import session_intent
        text = "能让前面那个桌面应用把进度分两条给我吗"
        decision = {"action": "resume", "segments": 2, "_selected": "forged-id"}
        model = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=json.dumps(decision))))
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=model))
        actual = await session_intent(context, "room", text, quoted=True)
        self.assertEqual(actual, {"action": "resume", "segments": 2})
        args = model.text_chat.await_args.kwargs
        self.assertEqual(json.loads(args["prompt"]), {"本轮用户原话": text, "是否带引用": True})
        self.assertEqual(args["contexts"], [])
        self.assertIsNone(args["func_tool"])
        model.text_chat.side_effect = TimeoutError
        self.assertIsNone(await session_intent(context, "room", text))

    async def test_quote_same_project_resumes_but_new_and_unrelated_work_are_independent(self):
        previous = agent_parameters(["dsh", "research", "检查训练脚本"])
        ident = str(uuid4())
        row = {"id": ident, "action": "agent.run", "state": "succeeded",
               "origin": json.dumps({"native_message_id": "origin"}), "params": json.dumps(previous),
               "result": '{"can_continue":true}'}
        service = SimpleNamespace(store=SimpleNamespace(session_history=lambda _: [row], list_for=lambda _, prefix: [row] if ident.startswith(prefix) else []), owned=AsyncMock(return_value=row))
        for argv, quote, expected in (
            (["dsh", "research", "继续检查"], None, ident),
            (["dsh", "--new", "research", "重新做"], "origin", None),
            (["dsh", "other", "继续"], "origin", None),
            (["dsh", "research", "重试训练"], "origin", ident),
            (["dsh", "--continue", ident, "research", "复查"], None, ident),
            (["dsh", "--continue", ident[:8], "research", "复查"], None, ident),
        ):
            params = agent_parameters(argv)
            with patch(CLASSIFIER, return_value={"action": "resume"}) as classifier:
                await _route_agent(service, None, SimpleNamespace(reply_to=quote), params, context=object())
                self.assertEqual(classifier.await_count, int(not quote and "--continue" not in argv))
            self.assertEqual(params.get("resume_task_id"), expected)
            self.assertNotIn("new", params)

    def test_combined_filters_and_named_workspace(self):
        from fat_fish.work.commands import work_help
        for role in ("owner", "global_admin", "trusted_group"):
            for line in work_help(role, []).splitlines():
                self.assertIn(" — ", line)
        args = ["project", "get", "-", "--type", "LOG,.txt", "--location", "训练 记录",
                "--from", "2026-05-01", "--to", "2026-05-03"]
        _, params = direct(args, natural=True)
        self.assertEqual(params, {"operation": "get", "project": "", "query": "", "extensions": [".log", ".txt"],
                                  "location": "训练 记录", "date_from": "2026-05-01", "date_to": "2026-05-03"})
        with self.assertRaises(ValueError):
            direct(args[:-1] + ["2026-04-30"])
        for engine in ("dsh", "codex"):
            self.assertEqual(agent_parameters([engine, "机器 学习", "检查"])["workspace_id"], "机器 学习")

    def test_model_options_and_powershell_paths_are_preserved(self):
        params = agent_parameters(["codex", "--model", "gpt-6.2-sol", "--effort", "medium", "work", "Goal"])
        self.assertEqual((params["model"], params["effort"], params["mode"]), ("gpt-6.2-sol", "medium", "app"))
        line = r'/work project get "C:\Research Projects\Alpha" epoch20'
        action, params = direct(line.split()[1:], command_text=line)
        self.assertEqual(action, "project.lookup")
        self.assertEqual(params, {"operation": "get", "project": r"C:\Research Projects\Alpha", "query": "epoch20"})

    async def test_complete_history_groups_turns_and_uses_newest_session(self):
        def task(goal, parent=None):
            params = agent_parameters(["codex", "lab", goal])
            if parent:
                params["resume_task_id"] = parent["id"]
            return {"id": str(uuid4()), "params": json.dumps(params), "origin": "{}",
                    "action": "agent.run", "state": "succeeded", "result": '{"can_continue":true}'}

        first = task("训练脚本")
        latest = task("训练结果", first)
        history = [latest, first]
        service = SimpleNamespace(store=SimpleNamespace(session_history=lambda _: history))
        message = SimpleNamespace(reply_to=None)
        params = agent_parameters(["codex", "lab", "继续"])
        with patch(CLASSIFIER, return_value={"action": "resume"}):
            await _route_agent(service, None, message, params, context=object())
        self.assertEqual(params["resume_task_id"], latest["id"])
        fresh = task("另一个话题 train.py")
        history.insert(0, fresh)
        with patch(CLASSIFIER, side_effect=[{"action": "resume"}, "ambiguous"]), self.assertRaisesRegex(ValueError, "多个匹配"):
            await _route_agent(service, None, message, agent_parameters(["codex", "lab", "继续"]), context=object())
        params = agent_parameters(["codex", "lab", "继续检查 train.py"])
        with patch(CLASSIFIER, side_effect=[{"action": "resume"}, "1"]):
            await _route_agent(service, None, message, params, context=object())
        self.assertEqual(params["resume_task_id"], fresh["id"])
        params = agent_parameters(["dsh", "lab", "继续"])
        await _route_agent(service, None, message, params, original_text="刚才的新会话继续",
                           intent={"action": "resume", "latest": True})
        self.assertEqual(params["resume_task_id"], fresh["id"])

    async def test_new_summary_scopes_task_prefix_and_receipt(self):
        import hashlib
        previous = agent_parameters(["codex", "lab-codex", "检查"])
        row = {"id": "12ab34cd-1234-4567-abcd-123456789abc", "action": "agent.run", "seq": 7,
               "state": "succeeded", "origin": "{}", "params": json.dumps(previous),
               "result": '{"can_continue":true,"summary":"answer"}'}
        history = [dict(row, id=str(uuid4()), result='{"can_continue":true,"summary":"other"}'), row]
        key = hashlib.sha256(f"work-agent-text:{row['id']}:7".encode()).hexdigest()
        service = SimpleNamespace(store=SimpleNamespace(session_history=lambda _: history),
                                  outbound_receipt_id=lambda room, operation: "receipt" if operation == key else None)

        async def route(reference, quote=None):
            params = agent_parameters(["codex", "lab-codex", "告诉我当时答了什么，不修改文件"])
            message = SimpleNamespace(reply_to=quote, conversation="room")
            text = f"让 Codex 在 lab-codex 新开一个会话，{reference}，{params['goal']}"
            intent = {"action": "summary"}
            if not quote:
                intent["task"] = reference.split()[1]
            result = await _route_agent(service, None, message, params, original_text=text, intent=intent)
            self.assertEqual(result[:2], ("new", row["id"]))
            self.assertNotIn("resume_task_id", params)
            self.assertTrue(params["goal"].endswith("answer"))

        reference = "参考上次成功提问的任务 12ab34cd 的结果"
        await route(reference)
        await route("引用原回执", "receipt")
        with self.assertRaisesRegex(ValueError, "核对"):
            await route("引用原回执", "unknown")
        with self.assertRaisesRegex(ValueError, "8 位"):
            await route(reference.replace("12ab34cd", "12ab"))
        history.append(dict(row, id=row["id"][:-1] + "d"))
        with self.assertRaisesRegex(ValueError, "唯一"):
            await route(reference)
