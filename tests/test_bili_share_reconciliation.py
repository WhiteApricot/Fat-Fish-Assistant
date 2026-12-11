"""Read-only reconciliation of public Bilibili share comments."""
import asyncio
import json
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, patch

from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.comment_publication import CommentPublication, comment_document
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.share import ShareDispatch, scheduled_mention_description
from fat_fish.tasks.store import TaskStore


class AutomaticTopLevelTests(unittest.IsolatedAsyncioTestCase):
    target = "https://www.bilibili.com/video/BV11TCgz8EFb"
    review = CommentIntent(target, "5678", 1, "一条公开短评")
    mention = CommentIntent(target, "5678", 1, "@接收者 一条推荐")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = PublicationStore(self.root / "ffa-external-operations.db", clock=lambda: 100)
        self.store = TaskStore(self.root / "ffa-external-reads.db", clock=lambda: 100)
        self.token = self.store.claim_recommendation("recipient", self.target)
        self.assertTrue(self.store.stage_scheduled_share(
            "recipient", self.target, self.token, "bilibili_mention", {"bot": "42", "fresh_video": True},
            delivery_text="一条推荐\n" + self.target,
        ))
        self.sent = []

    def publisher(self, *, before_post=None):
        async def submit(intent, check):
            if before_post is not None:
                await before_post()
            try:
                await asyncio.to_thread(check, "42")
            except PermissionError:
                raise NotSubmitted("revoked") from None
            self.sent.append(intent.body)
            raise OSError("Receipt lost after submission authorization")

        return SimpleNamespace(account="42", submit=submit)

    async def send_review(self, publisher):
        status = await CommentPublication(self.ledger, publisher).dispatch_autonomous(
            "recipient", "autonomous-review", self.review, revision=1,
            experience_origin="fixture", authorize=lambda: True,
        )
        return status["state"]

    async def send_mention(self, publisher):
        return await ShareDispatch(None, self.store).bilibili_mention(
            self.token, "recipient", Admission(authenticated=True, owner=True), self.mention, "77",
            authorize=lambda: True, publisher=publisher, scheduled=True,
        )

    async def test_review_first_blocks_scheduled_mention_after_reopen(self):
        self.assertEqual(await self.send_review(self.publisher()), "unknown")
        self.store = TaskStore(self.store.path, clock=lambda: 101)
        self.assertEqual(await self.send_mention(self.publisher()), "not_submitted")
        self.assertEqual(self.sent, [self.review.body])

    async def test_scheduled_mention_first_blocks_review_after_reopen(self):
        self.assertEqual(await self.send_mention(self.publisher()), "unknown")
        self.ledger = PublicationStore(self.ledger.path, clock=lambda: 101)
        self.assertEqual(await self.send_review(self.publisher()), "not_submitted")
        self.assertEqual(self.sent, [self.mention.body])

    async def test_simultaneous_publishers_only_authorize_one_send(self):
        arrived = 0
        release = asyncio.Event()

        async def ready():
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                release.set()
            await asyncio.wait_for(release.wait(), timeout=5)

        publisher = self.publisher(before_post=ready)
        states = await asyncio.gather(self.send_review(publisher), self.send_mention(publisher))
        self.assertCountEqual(states, ["unknown", "not_submitted"])
        self.assertEqual(len(self.sent), 1)

    async def test_definite_preflight_refusal_leaves_slot_free(self):
        async def refuse():
            raise NotSubmitted("preflight")

        self.assertEqual(await self.send_mention(self.publisher(before_post=refuse)), "not_submitted")
        self.assertEqual(await self.send_review(self.publisher()), "unknown")
        self.assertEqual(self.sent, [self.review.body])

    async def test_existing_scheduled_mention_with_unknown_receipt_also_blocks_review(self):
        intent = json.dumps({"account": "42", "peer": "77", **asdict(self.mention)}, sort_keys=True, ensure_ascii=False)
        self.store.clock = lambda: 90
        self.assertTrue(self.store.claim_share(self.token, "recipient", "bilibili_mention", "77",
                                              digest=sha256(intent.encode()).hexdigest(), mention_intent=intent,
                                              scheduled=True))
        self.ledger.prepare_automatic_comments(self.store.path)
        self.assertEqual(await self.send_review(self.publisher()), "not_submitted")
        self.assertEqual(self.sent, [])
        with self.store.transaction() as db:
            db.execute("DELETE FROM external_share_offer WHERE token=?", (self.token,))
        reopened = PublicationStore(self.ledger.path, clock=lambda: 101)
        self.assertFalse(reopened.claim_automatic_top_level("42", self.review, "review", "later-review"))

    async def test_existing_review_with_unknown_receipt_also_blocks_scheduled_mention(self):
        self.ledger.clock = lambda: 90
        self.assertIsNotNone(self.ledger.claim_autonomous_comment(
            "recipient", "old-review", comment_document(self.review, "42"), revision=1,
            authorize=lambda: True,
        ))
        self.ledger.prepare_automatic_comments(self.store.path)
        self.assertEqual(await self.send_mention(self.publisher()), "not_submitted")
        self.assertEqual(self.sent, [])


class ShareReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_retired_card_cannot_send_and_only_reconciles_exact_native_proof(self):
        from fat_fish.gateway.platform_gateway import PlatformGateway

        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gateway = PlatformGateway(private=path)
        store = TaskStore(path / "ffa-external-reads.db")
        admission = SimpleNamespace(principal_id="recipient")
        actor = Admission(authenticated=True, owner=True)
        peer = "77"
        account = SimpleNamespace(subject=peer)
        cli = path / "bili.mjs"
        cli.touch()
        retired = {"bot": "42", "retired_card": True}
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        ordinary = store.claim_recommendation(admission.principal_id, url)
        store.settle_recommendation(admission.principal_id, url, ordinary, submitted=True, share_evidence=retired)
        access = SimpleNamespace(dm_revision=lambda _: 1, resolve=lambda *_, **__: {
            "verified_mutual": True, "may_contact": True,
        })
        reader = SimpleNamespace(refresh_relationship=AsyncMock(return_value=True), verify_reply=AsyncMock(return_value=False))
        dm = SimpleNamespace(reply=AsyncMock())
        mention = SimpleNamespace(account="42", submit=AsyncMock(), read_public=AsyncMock())
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
                                       "FFA_BILI_WHALE_CLI": str(cli)}), \
                patch.object(gateway, "_refresh_share_actor", AsyncMock(return_value=actor)), \
                patch.object(gateway, "_share_actor", return_value=actor), \
                patch.object(gateway, "_share_bili_account", return_value=account), \
                patch("fat_fish.external_platform.bili_access.BiliAccessStore", return_value=access), \
                patch("fat_fish.external_platform.bili_poller.WhalePrivateReader", return_value=reader), \
                patch("fat_fish.external_platform.bili_dm_reply.WhalePrivatePublisher", return_value=dm), \
                patch("fat_fish.external_platform.bili_comment_post.WhaleCommentPublisher", return_value=mention), \
                patch.object(ShareDispatch, "messaging", new_callable=AsyncMock) as messaging:
            for channel in ("qq", "lark", "bilibili_dm", "bilibili_mention"):
                self.assertIn("来源失效", await gateway._bili_share(None, None, admission, ordinary, channel))

            for channel, ident in (("bilibili_dm", "12345"), ("bilibili_mention", "67890")):
                target = "https://www.bilibili.com/opus/" + ident
                token = store.claim_recommendation(admission.principal_id, target)
                draft = "已读内容推荐 · 探索记录\n" + target
                self.assertTrue(store.stage_scheduled_share(admission.principal_id, target, token, channel,
                                                            retired, delivery_text=draft))
                args = None, None, admission, token, channel
                self.assertIn("来源失效", await gateway._bili_share(*args, scheduled=True, extra_authorize=lambda: True))
                self.assertIsNone(store.share_state(token, channel, peer))

                intent = CommentIntent(target, "5678", 11, "@接收者 探索记录")
                version = json.dumps({"account": "42", "peer": peer, **asdict(intent)},
                                     sort_keys=True, ensure_ascii=False)
                self.assertTrue(store.claim_share(token, admission.principal_id, channel, peer, scheduled=True,
                                                 digest=sha256(version.encode()).hexdigest(), mention_intent=version))
                stamped = int(time.time())
                self.assertTrue(store.finish_share(token, channel, peer, "unknown", receipt=ident,
                                                  receipt_time=stamped))
                if channel == "bilibili_dm":
                    self.assertIn("待核对", await gateway._bili_share(*args, reconcile=True))
                    reader.verify_reply.return_value = True
                    self.assertIn("已通过", await gateway._bili_share(*args, reconcile=True))
                    reader.verify_reply.assert_awaited_with(peer, ident, draft, stamped)
                else:
                    proof = {"oid": "5678", "type": 11, "reply": ident, "root": "0", "parent": "0", "author": "42",
                             "body": intent.body, "visibility": 0, "created": stamped, "mentions": [peer]}
                    mention.read_public.return_value = {**proof, "mentions": ["88"]}
                    self.assertIn("仍待核对", await gateway._bili_share(*args, reconcile=True))
                    mention.read_public.return_value = proof
                    self.assertIn("已独立回读核验", await gateway._bili_share(*args, reconcile=True))
                    mention.read_public.assert_awaited_with(intent, ident)
                self.assertEqual(store.share_state(token, channel, peer), "submitted")
            messaging.assert_not_awaited()
            dm.reply.assert_not_awaited()
            mention.submit.assert_not_awaited()

    def test_scheduled_mention_only_admits_public_recommendation_description(self):
        target = "https://www.bilibili.com/video/BV11TCgz8EFb"
        evidence = {"fresh_video": True}
        offer = {"target": target, "evidence": evidence, "delivery_text": "这个结尾拐得真快。\n" + target}
        self.assertEqual(scheduled_mention_description(offer), "这个结尾拐得真快。")
        for body in ("请看 @另一个人", "看看 https://example.com/", "链接在 " + target):
            self.assertIsNone(scheduled_mention_description({**offer, "delivery_text": body + "\n" + target}))
        self.assertIsNone(scheduled_mention_description({"target": target, "evidence": evidence}))
        self.assertEqual(scheduled_mention_description({
            **offer, "evidence": {},
            "delivery_text": "已读内容推荐 · 小剧场\n内容概括（依据公开字幕）：说的是两个角色赶车。\n" + target,
        }), "说的是两个角色赶车。")

    async def test_scheduled_mention_submits_and_reconciles_same_body_without_own_link(self):
        from fat_fish.gateway.platform_gateway import PlatformGateway

        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gateway = PlatformGateway(private=path)
        store = TaskStore(path / "ffa-external-reads.db")
        principal, peer = "recipient", "77"
        channel = "bilibili_mention"
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        draft = "两个人把相亲谈成了面试，最后还一本正经问起工资。"
        intent = CommentIntent(url, "5678", 1, "@接收者 " + draft)
        token = store.claim_recommendation(principal, url)
        self.assertTrue(store.stage_scheduled_share(principal, url, token, channel,
                                                   {"bot": "42", "fresh_video": True},
                                                   delivery_text=draft + "\n" + url))
        admission = SimpleNamespace(principal_id=principal)
        actor = Admission(authenticated=True, owner=True)
        account = SimpleNamespace(subject=peer)
        cli = path / "bili.mjs"
        cli.touch()

        async def submit(value, check):
            self.assertEqual(value, intent)
            check("42")
            return "7890"

        publisher = SimpleNamespace(account="42", mention_name=AsyncMock(return_value="接收者"),
                                    submit=AsyncMock(side_effect=submit), read_public=AsyncMock(return_value=None))
        policy = SimpleNamespace(apply=lambda _: interaction)
        interaction = SimpleNamespace(enabled=True)
        tasks = SimpleNamespace(autonomous_comments=SimpleNamespace(target_allowed=lambda author: author == "42"))
        snapshot = json.dumps({"source": {"url": url}, "metadata": {"author_id": "42", "aid": "5678"}})
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42", "FFA_BILI_ENABLE_COMMENT_PUBLICATION": "1",
                                       "FFA_BILI_WHALE_CLI": str(cli)}), \
                patch.object(gateway, "_refresh_share_actor", AsyncMock(return_value=actor)), \
                patch.object(gateway, "_share_actor", return_value=actor), \
                patch.object(gateway, "_share_bili_account", return_value=account), \
                patch.object(gateway, "_start_external_reads", return_value=tasks), \
                patch("fat_fish.external_platform.interaction_settings.InteractionSettings", return_value=policy), \
                patch("fat_fish.external_platform.bili_comment_post.WhaleCommentPublisher", return_value=publisher), \
                patch("fat_fish.integrations.bilibili_read.read_target", AsyncMock(return_value=snapshot)):
            args = None, None, admission, token, channel
            self.assertEqual(await gateway._bili_share(*args, scheduled=True, extra_authorize=lambda: True), "unknown")
            _, stamp = store.share_receipt(token, channel, peer)
            publisher.read_public.return_value = {
                "oid": "5678", "type": 1, "reply": "7890", "root": "0", "parent": "0", "author": "42",
                "body": intent.body, "visibility": 0, "created": int(stamp), "mentions": [peer],
            }
            self.assertIn("已独立回读核验", await gateway._bili_share(*args, reconcile=True))
        publisher.submit.assert_awaited_once_with(intent, ANY)
        publisher.read_public.assert_awaited_with(intent, "7890")

    async def test_fresh_video_uses_scheduled_dm_without_a_memory_card(self):
        from fat_fish.gateway.platform_gateway import PlatformGateway

        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gateway = PlatformGateway(private=path)
        store = TaskStore(path / "ffa-external-reads.db")
        principal, peer = "recipient", "77"
        channel = "bilibili_dm"
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        body = "这条值得看看。依据：视频简介和弹幕。 " + url
        token = store.claim_recommendation(principal, url)
        self.assertTrue(store.stage_scheduled_share(principal, url, token, channel,
                                                    {"bot": "42", "fresh_video": True}, delivery_text=body))
        self.assertIsNone(store.share_offer(token, principal))
        self.assertIsNone(store.share_offer(token, principal, scheduled_channel="bilibili_mention"))
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(principal_id=principal, role=3))
        admission = runtime.authorize(None)
        account = SimpleNamespace(subject=peer)
        actor = Admission(authenticated=True, owner=True)
        cli = path / "bili.mjs"
        cli.touch()

        async def send(recipient, message, allow):
            self.assertEqual((recipient, message), (peer, body))
            self.assertTrue(await allow())
            return "12345", 100

        publisher = SimpleNamespace(reply=AsyncMock(side_effect=send))
        reader = SimpleNamespace(refresh_relationship=AsyncMock(return_value=True),
                                 verify_reply=AsyncMock(return_value=False))
        access = SimpleNamespace(dm_revision=lambda _: 1, resolve=lambda *_, **__: {
            "verified_mutual": True, "may_contact": True,
        })
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
                                      "FFA_BILI_WHALE_CLI": str(cli)}), \
                patch.object(gateway, "_refresh_share_actor", AsyncMock(return_value=actor)), \
                patch.object(gateway, "_share_actor", return_value=actor), \
                patch.object(gateway, "_share_bili_account", return_value=account), \
                patch("fat_fish.external_platform.bili_access.BiliAccessStore", return_value=access), \
                patch("fat_fish.external_platform.bili_poller.WhalePrivateReader", return_value=reader), \
                patch("fat_fish.external_platform.bili_dm_reply.WhalePrivatePublisher", return_value=publisher):
            args = runtime, None, admission, token, channel
            self.assertIn("仅用于", await gateway._bili_share(*args, scheduled=True))
            self.assertIn("已撤销", await gateway._bili_share(*args, scheduled=True, extra_authorize=lambda: False))
            publisher.reply.assert_not_awaited()
            self.assertEqual(await gateway._bili_share(*args, scheduled=True, extra_authorize=lambda: True), "unknown")
            self.assertEqual(await gateway._bili_share(*args, scheduled=True, extra_authorize=lambda: True), "unknown")
            self.assertIsNone(store.latest_share_token(principal))
            self.assertEqual(store.latest_share_token(principal, pending_dm=True), token)

            reader.verify_reply.return_value = True
            self.assertIn("已通过", await gateway._bili_share(*args, reconcile=True))
            reader.verify_reply.assert_awaited_with(peer, "12345", body, 100)
            publisher.reply.assert_awaited_once()
            self.assertIsNone(store.latest_share_token(principal, pending_dm=True))
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM external_recommendation WHERE token=?", (token,)).fetchone()[0],
                             "submitted")
            db.execute("UPDATE external_recommendation SET state='unknown' WHERE token=?", (token,))
        store = TaskStore(store.path, clock=lambda: 101)
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM external_recommendation WHERE token=?", (token,)).fetchone()[0],
                             "submitted")
        self.assertIsNone(store.share_offer(token, principal))
        self.assertIsNone(store.latest_share_token(principal))
        self.assertFalse(store.claim_share(token, principal, "qq", "another-channel"))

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
