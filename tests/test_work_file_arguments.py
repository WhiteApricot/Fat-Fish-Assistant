"""Preserve Windows file selectors through the existing chat command routes."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fat_fish.commands.registry import Command
from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.gateway.chat_preparation import prepare_chat
from fat_fish.gateway.management_event import _ManagementEvent
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.permissions.service import Admission
from fat_fish.work.service import WorkService


class WorkFileCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.gateway = PlatformGateway(private=root)
        self.service = WorkService(root / "work", {"worker_id": "pc", "token_sha256": "0" * 64})
        self.gateway._work_service = self.service
        self.link = SimpleNamespace(worker_id="pc", capabilities={"file.get", "file.find", "file.list"},
                                    send=AsyncMock())
        self.service.transport.link = self.link
        provider = ProviderId("qq", "test")
        self.actor = Account(provider, "456")
        self.room = Conversation(provider, "123", ChatKind.PRIVATE, self.actor.subject, "private")
        self.admission = Admission("owner-principal", Role.OWNER, "open")
        self.runtime = SimpleNamespace(authorize=lambda message: self.admission,
                                       identities=SimpleNamespace(authorization_revision=lambda: 1))
        self.event = SimpleNamespace(get_extra=lambda key, default=None: default)

    def message(self, text):
        return MessageEvent(self.room, self.actor, str(uuid4()), 1, text)

    async def slash(self, text):
        message = self.message(text)
        allowed = lambda: True
        prepared = await prepare_chat(self.gateway, self.event, message, self.runtime,
                                      SimpleNamespace(provider=object()), self.admission,
                                      None, allowed, message, None, private=True)
        name, *args = prepared.words
        return await self.gateway._dispatch_command(self.runtime, message, self.admission,
                                                     Command(name[1:].lower(), tuple(args)), self.event, allowed)

    def assert_dispatched(self, action, params):
        call = self.link.send.await_args
        self.assertEqual(call.args, ("task.submit",))
        self.assertEqual((call.kwargs["action"], call.kwargs["params"]), (action, params))
        stored = self.service.store.get(call.kwargs["task_id"])
        self.assertEqual(json.loads(stored["params"]), params)

    async def test_native_slash_syntax_preserves_exact_path_and_search_text(self):
        for text, action, key, value in (
            ('/work get reports "验收 文档.txt"', "file.get", "path", "验收 文档.txt"),
            (r"/work get reports 目录  有空格\验收  文档.txt", "file.get", "path", r"目录  有空格\验收  文档.txt"),
            (r'/work list reports "项目 文件\子目录\"', "file.list", "path", "项目 文件\\子目录\\"),
            ('/work find reports "研究  结果*.txt"', "file.find", "query", "研究  结果*.txt"),
            ("/work list reports", "file.list", "path", ""),
        ):
            with self.subTest(text=text):
                await self.slash(text)
                self.assert_dispatched(action, {"root": "reports", key: value})

    async def test_natural_structured_get_retains_selector_without_shell_escaping(self):
        message = self.message("请发送登记目录里的那份文档")
        self.event.unified_msg_origin = "fixture"
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text=json.dumps({"action": "get"}))))
        self.gateway.context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=provider))
        for path in (r"研究\验收  文档.txt", r'"研究\验收  文档.txt"'):
            with self.subTest(path=path):
                command = self.gateway.commands.proposal("work", ["get", "reports", path])
                self.assertIsNotNone(command)
                original = self.message(message.text)
                await self.gateway._dispatch_command(self.runtime, original, self.admission, command,
                                                     _ManagementEvent(self.event, original), lambda: True)
                self.assert_dispatched("file.get", {"root": "reports", "path": r"研究\验收  文档.txt"})

    async def test_invalid_syntax_is_explained_before_any_worker_dispatch(self):
        for text, reason in (
            ('/work get reports "未闭合 文档.txt', "一对英文双引号"),
            ('/work get reports "路径" 多余', "一对英文双引号"),
            ('/work get reports "不支持?.txt"', "不支持的字符"),
            ('/work find reports ""', "请提供"),
        ):
            with self.subTest(text=text):
                self.assertIn(reason, await self.slash(text))
        self.link.send.assert_not_awaited()
