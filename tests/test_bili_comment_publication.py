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

    async def test_verified_readback_durably_hands_off_only_public_interaction_metadata(self):
        origin = '["origin-room","owner-account"]'
        self.version, self.digest = self.ledger.save(
            "owner", "operation", comment_document(self.intent, "42", experience_origin=origin), previous_version=1,
        )
        self.approve()
        self.publisher.read_public.return_value = None
        self.assertEqual(await self.dispatch(), "unknown")
        self.assertEqual(self.ledger.due_experiences(), [])
        self.publisher.read_public.return_value = self.row
        args = "owner", "operation", self.version, self.digest
        self.assertEqual(await self.service.reconcile(*args, authorize=lambda: True), "succeeded")
        reopened = PublicationStore(self.ledger.path, clock=lambda: self.timeline[0])
        expected = ("operation", "owner", self.intent.target, origin, "60", "42", 100, True)
        self.assertEqual(reopened.due_experiences(), [expected])
        reopened.finish_experience("operation", retry=True)
        self.assertEqual(reopened.due_experiences(), [])
        self.timeline[0] += 60
        self.assertEqual(reopened.due_experiences(), [expected])
        reopened.finish_experience("operation")
        self.assertEqual(await self.service.reconcile(*args, authorize=lambda: True), "succeeded")
        self.assertEqual(reopened.due_experiences(), [])
        self.publisher.submit.assert_awaited_once()

    async def test_autonomous_comment_reserves_policy_quota_and_stops_after_unknown(self):
        intent = CommentIntent(self.intent.target, self.intent.oid, self.intent.comment_type, "public fixture")
        row = {**self.row, "root": "0", "parent": "0", "body": intent.body}

        async def submit(proposed, check):
            self.assertEqual(proposed, intent)
            await asyncio.to_thread(check, "42")
            return "60"

        self.publisher.submit.side_effect = submit
        self.publisher.read_public.return_value = None

        async def send(operation, allowed):
            return await self.service.dispatch_autonomous("owner", operation, intent, revision=3,
                                                          experience_origin="origin", authorize=lambda: allowed)

        self.assertEqual(await send("disabled", False), {"state": "not_claimed"})
        result = await send("automatic", True)
        self.assertEqual(result["state"], "unknown")
        self.timeline[0] += 31 * 86400
        self.assertEqual(await send("other", True), {"state": "not_claimed"})
        self.publisher.submit.assert_awaited_once()
        self.publisher.read_public.return_value = row
        proof = await self.service.reconcile("owner", result["operation"], result["version"], result["fingerprint"],
                                             authorize=lambda: True)
        self.assertEqual(proof, "succeeded")
        self.assertEqual(self.ledger.due_experiences()[0][0], "automatic")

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
