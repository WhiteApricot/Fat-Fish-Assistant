"""End-to-end notification flow with an in-process SDK stub."""

from pathlib import Path
from dataclasses import replace
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock

from fat_fish.external_platform.xhs_interaction import Policy
from fat_fish.external_platform.xhs_interaction_transport import InteractionTransport
from fat_fish.gateway.xhs_interaction import run_automatic
from fat_fish.tasks.xhs_interactions import process_notifications

NOTE, USER, BOT, CID, REPLY = [str(i) * 24 for i in range(1, 6)]


def comment(author, cid, body):
    return {"id": cid, "note_id": NOTE, "user_info": {"user_id": author}, "status": 0,
            "invalid": False, "content": body, "create_time": int(time.time() * 1000)}


class Stub(InteractionTransport):
    def __init__(self, root):
        self.account = BOT
        self.root = root
        self.events = []
        self.submits = []
        self.parent = comment(USER, CID, "你好")
        self.public = True
        self.reads = 0
        self.delete = False

    async def read(self, task):
        return {"note_id": NOTE, "title": "笔记", "user": {"user_id": BOT},
                "public_verified": self.public, "desc": "公开材料", "private": "MARKER"}

    async def call(self, method, *args, **kwargs):
        if method == "get_notification_mentions":
            return {"message_list": self.events}
        if method == "get_comments":
            self.reads += 1
            if self.delete and self.reads == 2:
                return {"comments": []}
            return {"comments": [self.parent]}
        if method == "_main_api_post":
            self.submits.append(args[1])
            child = comment(BOT, REPLY, args[1]["content"])
            child["target_comment"] = {"id": CID, "user_info": self.parent["user_info"]}
            self.parent["sub_comments"] = [child]
            return {"comment": child}
        raise AssertionError(method)


class TransportTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = Stub(Path(tmp.name))
        self.db = self.client.interaction_ledger()
        self.db.change(Policy(mode="restricted", automatic=frozenset({"reply"})))
        self.propose = AsyncMock(return_value="晚上好")
        self.authorize = AsyncMock(return_value=True)
        await self.process()
        self.client.events.append({"item_info": {"id": NOTE}, "comment_info": {"id": CID}})

    async def process(self):
        return await process_notifications(self.client, self.propose, self.authorize)

    async def test_complete(self):
        self.assertEqual(await self.process(), ["observed"])
        self.assertEqual(await self.process(), [])
        self.propose.assert_awaited_once_with({
            "trigger": "owned_post_comment", "public_title": "笔记", "text": "你好",
            "context": {"kind": "dynamic", "text": "公开材料", "coverage": "dynamic_body"},
        })
        self.assertEqual(self.client.submits, [dict(note_id=NOTE, content="晚上好",
                                                    at_users=[], target_comment_id=CID)])

    async def test_notification_with_synchronized_owner_submits_once(self):
        from dataclasses import replace

        owner = self.client.parent["user_info"]["user_id"]
        policy = replace(self.db.policy(), owners=frozenset({owner}), known=frozenset({owner}))
        self.assertEqual(await process_notifications(
            self.client, self.propose, self.authorize, policy_override=policy), ["observed"])
        self.assertEqual(await process_notifications(
            self.client, self.propose, self.authorize, policy_override=policy), [])
        self.assertEqual(len(self.client.submits), 1)

    async def test_private(self):
        self.client.public = False
        self.assertEqual(await self.process(), [])
        self.propose.assert_not_awaited()
        self.assertFalse(self.client.submits)

    async def test_deleted(self):
        self.client.delete = True
        self.assertEqual(await self.process(), [])
        self.propose.assert_awaited_once()
        self.assertFalse(self.client.submits)

    async def test_off(self):
        self.authorize.side_effect = [True, True, True, False]
        self.assertEqual(await self.process(), [])
        self.assertFalse(self.client.submits)

    async def test_revoked_owner_never_polls(self):
        self.db.change(replace(self.db.policy(), grant_owner="owner",
                               grant_room='["qq","a","bot","private","owner","thread"]'))
        runtime = SimpleNamespace(authorize=lambda message: None)
        gateway = SimpleNamespace(communication=lambda: runtime, context=None, memory_bridge=None)
        self.client.poll_interactions = AsyncMock()
        self.assertEqual(await run_automatic(gateway, self.client, self.authorize), [])
        self.client.poll_interactions.assert_not_awaited()

    async def test_reenable_does_not_process_stale_backlog(self):
        self.assertTrue(await self.client.poll_interactions())
        self.db.change(replace(self.db.policy(), mode="off"))
        self.db.change(replace(self.db.policy(), mode="restricted"))
        self.assertEqual(await self.process(), [])
        self.propose.assert_not_awaited()
