"""Read-only reconciliation of public Bilibili share comments."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock

from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.share import ShareDispatch
from fat_fish.tasks.store import TaskStore


class ShareReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_mention_readback_requires_original_author_peer_body_and_time_after_restart(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(temp) / "tasks.sqlite"
        store = TaskStore(path, clock=lambda: 100.25)
        dispatcher = ShareDispatch(None, store)
        actor = Admission(authenticated=True, explicit_grant=True)
        url = "https://www.bilibili.com/opus/1234"
        recipient, peer = "recipient", "77"
        token = store.claim_recommendation(recipient, url)
        store.settle_recommendation(recipient, url, token, submitted=True, share_evidence={})
        intent = CommentIntent(url, "5678", 11, "@接收者 分享链接：" + url)

        async def submit(value, check):
            self.assertEqual(value, intent)
            check("42")
            return "7890"

        publisher = SimpleNamespace(account="42", submit=AsyncMock(side_effect=submit),
                                    read_public=AsyncMock(return_value=None))
        self.assertEqual(await dispatcher.bilibili_mention(token, recipient, actor, intent, peer,
                                                           authorize=lambda: True, publisher=publisher), "unknown")
        self.assertEqual(store.share_receipt(token, "bilibili_mention", peer), ("7890", 100.25))
        self.assertEqual(store.latest_share_token(recipient, pending_channel="bilibili_mention"), token)
        self.assertIsNone(store.latest_share_token("other", pending_channel="bilibili_mention"))
        self.assertIsNone(store.latest_share_token(recipient, pending_dm=True))

        restored = ShareDispatch(None, TaskStore(path, clock=lambda: 101))
        publisher.read_public.reset_mock()
        accepted = {"oid": "5678", "type": 11, "reply": "7890", "root": "0", "parent": "0",
                    "author": "42", "body": intent.body, "visibility": 0, "created": 100, "mentions": [peer]}
        for subject, account, mention, allowed, status in (
            ("other", "42", peer, True, "already_chosen"),
            (recipient, "43", peer, True, "unknown"),
            (recipient, "42", "88", True, "already_chosen"),
            (recipient, "42", peer, False, "unknown"),
        ):
            publisher.account = account
            self.assertEqual(
                await restored.reconcile_bilibili_mention(token, subject, mention,
                                                          authorize=lambda: allowed, publisher=publisher),
                status,
            )
        publisher.read_public.assert_not_awaited()
        for field, value in (("mentions", ["88"]), ("body", "unrelated"), ("author", "43"), ("created", 99),
                             ("oid", "500"), ("reply", "500"), ("root", "500"), ("visibility", 1)):
            with self.subTest(field=field):
                publisher.read_public.return_value = dict(accepted, **{field: value})
                self.assertEqual(await restored.reconcile_bilibili_mention(
                    token, recipient, peer, authorize=lambda: True, publisher=publisher,
                ), "unknown")

        publisher.read_public.reset_mock()
        with store.transaction() as db:
            original = db.execute("SELECT mention_intent FROM external_share_operation WHERE token=?",
                                  (token,)).fetchone()[0]
            db.execute("UPDATE external_share_operation SET mention_intent=? WHERE token=?", ("{}", token))
        self.assertEqual(await restored.reconcile_bilibili_mention(
            token, recipient, peer, authorize=lambda: True, publisher=publisher,
        ), "unknown")
        publisher.read_public.assert_not_awaited()
        with store.transaction() as db:
            db.execute("UPDATE external_share_operation SET mention_intent=? WHERE token=?", (original, token))
        publisher.read_public.return_value = accepted
        self.assertEqual(await restored.reconcile_bilibili_mention(
            token, recipient, peer, authorize=lambda: True, publisher=publisher,
        ), "submitted")
        publisher.read_public.assert_awaited_once_with(intent, "7890")
        publisher.submit.assert_awaited_once_with(intent, ANY)
        self.assertIsNone(store.latest_share_token(recipient, pending_channel="bilibili_mention"))
