"""Run native text adapters without executing model code or using a provider."""
import asyncio
from importlib.util import find_spec
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from fat_fish.permissions.native_plugins import call_scoped
from fat_fish.permissions.plugin_adapter import run, validate, verify_case


def expression(body):
    return "def adapt(text):\n    return " + body


class AdapterSyntax(unittest.TestCase):
    def test_conditionals_and_slices(self):
        code = """def adapt(text):
    body = text.strip()
    if body.startswith('[') and ']' in body:
        end = body.find(']')
        return body[end + 1:].lstrip()
    return body.upper() if len(body) < 3 else body[-3:]
"""
        self.assertEqual(run(code, "  [title] Example"), "Example")
        self.assertEqual(run(code, "xy"), "XY")
        self.assertEqual(run(code, "details"), "ils")
        self.assertEqual(run(expression("text.replace('a', 'A', 1)"), "aa"), "Aa")

    def test_reject_nonlocal_or_unbounded_operations_even_in_dead_code(self):
        for line in (
            "import os", "return str(text)", "return text.__class__", "return text.format(text)",
            "return open(text)", "return text * 900000", "return lambda: text",
            "while True: pass", "text[0] = 'a'", "return adapt(text)", "return text.lower",
            "return [x for x in text]", "return f'{text}'", "return text + b'!'", "return",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                validate("def adapt(text):\n    if False:\n        " + line + "\n    return text")
        for code in ("@evil\ndef adapt(text): return text", "def adapt(text=foo()): return text",
                     "def adapt(text: Evil): return text", "def adapt(text): text = 'a'",
                     expression(" + ".join(["text"] * 100)), "x" * 4100):
            with self.assertRaises(ValueError):
                validate(code)

    def test_examples_must_match_real_handler_policy(self):
        listener = ["event_message_type"]
        verify_case("input", expression("text.upper()"), listener, "ok", "OK")
        verify_case("guard", expression("''"), listener, "ok", "")
        verify_case("output", expression("text.upper()"), ["command"], "ok", "OK")
        for phase, kinds, text, expected in (
            ("input", ["command"], "cmd option", "other option"),
            ("input", listener, "hi", "/admin"),
            ("input", listener, "ok", " "),
            ("guard", listener, "/manual", ""),
            ("guard", ["regex"], "abc", ""),
            ("guard", ["command_group"], "abc", ""),
            ("guard", listener, "abc", "changed"),
            ("output", listener, "ok", "  "),
        ):
            with self.subTest(phase=phase, kinds=kinds, expected=expected), self.assertRaises(ValueError):
                verify_case(phase, expression(repr(expected)), kinds, text, expected)

    def test_feedback_scope_and_revocation(self):
        from fat_fish_management import plugin_feedback as feedback
        from fat_fish_management.plugin_inventory import atomic_json, save
        from fat_fish.permissions.native_plugins import load_grants
        from fat_fish.communication.model import ChatKind, Conversation, ProviderId

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "private").mkdir()
            room = Conversation(ProviderId("qq", "test"), "900", ChatKind.GROUP, "42", "42")
            path = root / "private" / "grants.json"
            row = {"name": "example", "sha256": "a"*64}
            save(root, {"example": row})
            plan = dict(handler="parse", phase="input", code=expression("text.lower()"))
            data = dict(plugin="example", sha256=row["sha256"], status="active", adapter=plan)
            ticket = feedback.path_for(root, row["name"], row["sha256"])
            atomic_json(ticket, dict(data, id=feedback.model.digest(data)))
            self.assertEqual(load_grants(path, room)["example"]["adapter"], plan)
            save(root, {"example": dict(row, sha256="b"*64)})
            self.assertNotIn("adapter", load_grants(path, room)["example"])
            save(root, {"example": row})
            ticket.unlink()
            self.assertNotIn("adapter", load_grants(path, room)["example"])

    def test_bounds_and_input_errors(self):
        for operation in ("text.replace('', text)", "text.upper() + text", "text[::0]",
                          "text[8192]", "text + 1", "unknown", "len(text)", "text.find()"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                run(expression(operation), "x" * 8192)
        with self.assertRaises(ValueError):
            run(expression("text"), "x" * 8193)
        self.assertEqual(run(expression("text.replace('', 'x', 1)"), "cat"), "xcat")


class AdapterRuntime(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plan = dict(handler="parse", phase="input", code=expression("text.upper()"))
        self.rows = {"one": {"adapter": self.plan}, "two": {}}
        self.data = {"_ffa_native_selected": {"one", "two"}, "_ffa_native_grants": lambda: self.rows,
                     "_ffa_platform_authorize": lambda: True}
        self.event = SimpleNamespace(message_str="hello", role="member", get_extra=self.data.get,
                                     stop_event=Mock(), get_result=lambda: self.result,
                                     set_result=lambda result: setattr(self, "result", result))
        self.result = None

    async def consume(self, name="one", handler="parse", category="listener"):
        seen = []

        async def source():
            seen.append(self.event.message_str)
            yield None

        async for _ in call_scoped(self.event, name, source(), handler, category):
            self.assertNotEqual(self.event.message_str, "HELLO")
        return seen

    async def test_scoped_input_and_rollback(self):
        self.assertEqual(await self.consume(), ["HELLO"])
        self.assertEqual(await self.consume(name="two"), ["hello"])
        self.assertEqual(await self.consume(handler="different"), ["hello"])
        self.plan["code"] = expression("text[8192]")
        self.assertEqual(await self.consume(), ["hello"])
        self.plan["code"] = expression("'/help'")
        self.assertEqual(await self.consume(), ["hello"])
        self.event.message_str = "start value"
        self.assertEqual(await self.consume(category="command"), ["start value"])
        self.plan["code"] = expression("text.replace('value', 'new')")
        self.assertEqual(await self.consume(category="command"), ["start new"])

    async def test_guard_excludes_commands_and_does_not_stop_event(self):
        self.plan.update(phase="guard", code=expression("'' if text else 'ok'"))
        self.assertEqual(await self.consume(), [])
        self.event.stop_event.assert_not_called()
        self.assertEqual(await self.consume(category="command"), ["hello"])
        self.data["_ffa_reply_is_command"] = True
        self.assertEqual(await self.consume(), ["hello"])

    async def test_restore_on_cancel_and_recheck_between_yields(self):
        async def source():
            self.assertEqual(self.event.message_str, "HELLO")
            yield None
            self.assertEqual(self.event.message_str, "hello")
            yield None

        async def cancel():
            raise asyncio.CancelledError()
            yield None

        wrapped = call_scoped(self.event, "one", source(), "parse", "listener")
        await anext(wrapped)
        del self.rows["one"]["adapter"]
        await anext(wrapped)
        await wrapped.aclose()
        self.rows["one"]["adapter"] = self.plan
        with self.assertRaises(asyncio.CancelledError):
            await anext(call_scoped(self.event, "one", cancel(), "parse", "listener"))
        self.assertEqual(self.event.message_str, "hello")

    @unittest.skipUnless(find_spec("astrbot"), "Requires AstrBot")
    async def test_yield_output_is_local_and_never_rewrites_a_previous_response(self):
        from astrbot.core.message.message_event_result import MessageEventResult
        from astrbot.core.pipeline.context_utils import call_handler

        original = MessageEventResult().message("first").stop_event()
        multi = MessageEventResult().message("second").message("third")

        async def source(event):
            yield original
            yield multi
            yield None

        self.plan["phase"] = "output"
        wrapped = call_scoped(self.event, "one", call_handler(self.event, source), "parse", "listener")
        await anext(wrapped)
        self.assertEqual(self.result.chain[0].text, "FIRST")
        self.assertTrue(self.result.is_stopped())
        self.assertEqual(original.chain[0].text, "first")
        await anext(wrapped)
        self.assertIs(self.result, multi)
        self.result = original
        await anext(wrapped)
        self.assertIs(self.result, original)
        await wrapped.aclose()
