import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.comment_publication import CommentPublication, comment_document
from fat_fish.external_platform.publication import PublicationStore


class CommentPublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.timeline = [100]
        self.ledger = PublicationStore(Path(folder.name) / "ledger.db", clock=lambda: self.timeline[0])
        self.intent = CommentIntent("https://www.bilibili.com/opus/1234", "5678", 11, "fixture", "28", "29")
        self.row = {"oid": "5678", "type": 11, "reply": "60", "root": "28", "parent": "29",
                    "author": "42", "body": "fixture", "created": 100, "visibility": 0}
        self.publisher = SimpleNamespace(account="42", submit=AsyncMock(side_effect=self.submit),
                                         read_public=AsyncMock(return_value=self.row.copy()))
        self.service = CommentPublication(self.ledger, self.publisher)
        self.version, self.digest = self.ledger.save("owner", "operation", comment_document(self.intent, self.publisher.account),
                                                     previous_version=0)

    async def submit(self, intent, check):
        self.assertEqual(intent, self.intent)
        await asyncio.to_thread(check, self.publisher.account)
        return self.row["reply"]

    def approve(self):
        self.assertTrue(self.ledger.previewed("owner", "operation", self.version, self.digest))
        self.assertTrue(self.ledger.approve("owner", "operation", self.version, self.digest, "confirmation", expires=180))

    async def dispatch(self):
        return await self.service.dispatch("owner", "operation", self.version, self.digest, authorize=lambda: True)

    async def test_dispatch_requires_preview_approval_and_single_claim(self):
        self.assertEqual(await self.dispatch(), "not_claimed")
        self.approve()
        self.assertEqual(await self.dispatch(), "succeeded")
        self.assertEqual(await self.dispatch(), "not_claimed")
        self.publisher.submit.assert_awaited_once()
        self.publisher.read_public.assert_awaited_once_with(self.intent, "60")

    async def test_unknown_stays_fenced_until_matching_public_readback(self):
        self.approve()
        self.publisher.read_public.return_value = {**self.row, "visibility": 17}
        self.assertEqual(await self.dispatch(), "unknown")
        self.assertEqual(await self.dispatch(), "not_claimed")
        self.publisher.read_public.return_value = {**self.row, "parent": "27"}
        receipt = lambda: self.service.reconcile("owner", "operation", self.version, self.digest, authorize=lambda: True)
        self.assertEqual(await receipt(), "unknown")
        self.publisher.read_public.return_value = self.row
        self.assertEqual(await receipt(), "succeeded")
        self.publisher.submit.assert_awaited_once()

    async def test_missing_tool_credentials_do_not_consume_dispatch_again(self):
        self.approve()
        self.publisher.submit.side_effect = NotSubmitted("profile_of_tool")
        self.assertEqual(await self.dispatch(), "not_submitted")
        self.assertEqual(await self.dispatch(), "not_claimed")
        self.publisher.read_public.assert_not_awaited()

    async def test_expired_approval_cannot_reach_network_submission(self):
        async def expired(intent, check):
            self.timeline[0] = 180
            with self.assertRaises(PermissionError):
                await asyncio.to_thread(check, "42")
            raise NotSubmitted("revoked")

        self.approve()
        self.publisher.submit.side_effect = expired
        self.assertEqual(await self.dispatch(), "not_submitted")
        self.publisher.read_public.assert_not_awaited()
