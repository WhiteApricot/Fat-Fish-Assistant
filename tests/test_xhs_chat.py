from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import tempfile
import unittest

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.xhs_chat import XhsChatStore
from fat_fish.external_platform.xhs_chat_transport import (
    XhsChatProvider, extract_message_text, parse_chat_summary,
)


class XhsChatStoreTests(unittest.TestCase):
    def setUp(self):
        self.bot = "a" * 24
        self.peer = "b" * 24
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = XhsChatStore(Path(self.tmp.name) / "xhs-chat.sqlite3", self.bot)

    def test_settings_and_access(self):
        self.assertFalse(self.store.settings().enabled)
        cfg = self.store.update_settings(enabled=True, mode="auto", grade="C")
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.mode, "auto")
        self.assertEqual(cfg.grade, "C")
        self.assertEqual(self.store.get_access(self.peer), "default")
        self.assertEqual(self.store.set_access(self.peer, "allow"), "allow")
        self.assertEqual(self.store.get_access(self.peer), "allow")

    def test_bind_challenge_verify_and_unlink(self):
        code, _ = self.store.create_invite("owner-1", self.peer)
        self.assertIsNone(self.store.verify_link(self.peer, "WRONG"))
        self.assertEqual(self.store.verify_link(self.peer, code), "owner-1")
        self.assertEqual(len(self.store.bindings("owner-1")), 1)
        self.assertTrue(self.store.unlink("owner-1"))
        self.assertEqual(self.store.bindings("owner-1"), [])

    def test_group_rules(self):
        rule = self.store.set_group_rule("g-123", allowed=True, mode="mention", memory=True, summary=False)
        self.assertTrue(rule.allowed)
        self.assertEqual(rule.mode, "mention")
        self.assertTrue(rule.memory)
        self.assertEqual(len(self.store.list_groups()), 1)

    def test_apply_messages_baseline_and_dedup(self):
        first = self.store.apply_messages("private", self.peer, [
            {"id": "m1", "store_id": 10, "sender_id": self.peer, "content": "old"},
        ])
        self.assertEqual(first, [])
        second = self.store.apply_messages("private", self.peer, [
            {"id": "m1", "store_id": 10, "sender_id": self.peer, "content": "old"},
            {"id": "m2", "store_id": 11, "sender_id": self.bot, "content": "self"},
            {"id": "m3", "store_id": 12, "sender_id": self.peer, "content": "revoked", "revoked": True},
            {"id": "m4", "store_id": 13, "sender_id": self.peer, "content": "hello"},
        ])
        self.assertEqual([m["id"] for m in second], ["m4"])

    def test_parse_chat_summary(self):
        rows = parse_chat_summary({"data": {"chats": [
            {"chat_user_id": self.peer, "max_store_id": 42, "last_msg_time": 100, "last_msg_content": "hi"},
            {"invalid": True},
        ]}})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["conv_id"], self.peer)
        self.assertEqual(rows[0]["max_store_id"], 42)

    def test_is_dm_allowed_rules(self):
        self.assertFalse(self.store.is_dm_allowed(self.peer))
        code, _ = self.store.create_invite("owner-1", self.peer)
        self.store.verify_link(self.peer, code)
        self.assertTrue(self.store.is_dm_allowed(self.peer))
        self.store.set_access(self.peer, "deny")
        self.assertFalse(self.store.is_dm_allowed(self.peer))
        self.store.set_access(self.peer, "allow")
        self.assertTrue(self.store.is_dm_allowed(self.peer))

    def test_extract_message_text(self):
        self.assertEqual(extract_message_text({"content": "hello"}), "hello")
        self.assertEqual(extract_message_text({"content": json.dumps({"text": "hi json"})}), "hi json")
        self.assertEqual(extract_message_text({"content": json.dumps({"foo": "bar"})}), "")
        self.assertEqual(extract_message_text({"content": ""}), "")

    def test_send_checked_fail_closed(self):
        async def allow():
            return True

        provider = XhsChatProvider(None, allow, Path(self.tmp.name), self.bot)
        target = SimpleNamespace(conversation_id=self.peer, user_id=self.peer)
        msg = SimpleNamespace(text="hello")
        with self.assertRaises(NotSubmitted):
            asyncio.run(provider.send_checked(target, msg, allow))
        provider.store.update_settings(enabled=True)
        with self.assertRaises(NotSubmitted):
            asyncio.run(provider.send_checked(target, msg, allow))
