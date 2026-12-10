import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher
from fat_fish.external_platform.comment_publication import CommentPublication, comment_document
from fat_fish.external_platform.publication import PublicationStore


class WhaleReplyPreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        (base / "commands").mkdir()
        (base / "commands" / "comment.mjs").touch()
        (base / ".bili-ai").mkdir()
        (base / ".bili-ai" / "credentials.json").touch()
        self.publisher = WhaleCommentPublisher(base, base, "42")
        self.intent = CommentIntent("https://www.bilibili.com/opus/1234", "5678", 11, "fixture", "28", "29")
        self.row = {"oid": "5678", "type": 11, "reply": "29", "root": "28", "parent": "28",
                    "author": "43", "visibility": 0}

    async def test_deleted_restricted_or_mismatched_parent_never_reaches_submit_bridge(self):
        for row in (None, {**self.row, "oid": "4"}, {**self.row, "root": "20"},
                    {**self.row, "visibility": 17}, {**self.row, "reply": "60"},
                    {**self.row, "type": 17}, {**self.row, "author": ""}):
            with self.subTest(row=row), patch.object(self.publisher, "read_public", AsyncMock(return_value=row)), patch(
                "fat_fish.external_platform.bili_comment_post.DshStdio"
            ) as bridge:
                with self.assertRaisesRegex(NotSubmitted, "preflight"):
                    await self.publisher.submit(self.intent, lambda _: self.fail("Unexpected authorization"))
                bridge.assert_not_called()

    async def test_verified_root_and_nested_parent_use_separate_receipt_coordinates(self):
        from dataclasses import replace

        root = replace(self.intent, parent="28")
        root_row = {**self.row, "reply": "28", "root": "0", "parent": "0"}
        with patch.object(self.publisher, "read_public", AsyncMock(side_effect=[root_row, self.row])) as read:
            await self.publisher._require_public_parent(root)
            read.assert_awaited_once_with(replace(root, root=None, parent=None), "28")
            await self.publisher._require_public_parent(self.intent)
            self.assertEqual(read.await_args.args, (self.intent, "29"))


class ReplyCandidateEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.intent = CommentIntent("https://www.bilibili.com/opus/1234", "5678", 11, "read-only")
        self.notice = {"reply": "29", "root": "28", "author": "44", "time": 99, "title": "old notification"}
        self.public = {"oid": "5678", "type": 11, "reply": "29", "root": "28", "parent": "28",
                       "author": "44", "visibility": 0, "body": "verified body", "created": 98}
        self.parent = {**self.public, "reply": "28", "root": "0", "parent": "0", "author": "42"}
        self.publisher = SimpleNamespace(account="42", read_public=AsyncMock())

    async def test_direct_reply_requires_independent_public_parent_owned_by_bot(self):
        from fat_fish.external_platform.bili_reply_candidates import _verified_candidate

        self.publisher.read_public.side_effect = [self.public, self.parent]
        row = await _verified_candidate(self.publisher, self.intent, self.notice, 100)
        self.assertEqual(row, {"comment_id": "29", "thread_root": "28", "trigger": "direct_reply",
                               "published_at": 98, "text": "verified body", "truncated": False})
        self.assertEqual(self.publisher.read_public.await_args.args, (self.intent, "28"))
        self.publisher.read_public.side_effect = [self.public, {**self.parent, "author": "43"}]
        self.assertIsNone(await _verified_candidate(self.publisher, self.intent, self.notice, 100))

    async def test_reply_parent_context_requires_public_exact_receipt_and_keeps_legacy_proof(self):
        from fat_fish.external_platform.bili_reply_candidates import _verified_candidate, revalidate_reply_candidate

        self.publisher.read_public.side_effect = [self.public, self.parent]
        candidate = await _verified_candidate(self.publisher, self.intent, self.notice, 100, include_parent=True)
        self.assertEqual(candidate["public_parent_comment"], self.parent["body"])
        proof = {"notice": self.notice, "candidate": candidate}
        self.publisher.read_public.side_effect = [self.public, {**self.parent, "body": "another comment"}]
        with patch("fat_fish.external_platform.bili_reply_candidates.time.time", return_value=100):
            self.assertFalse(await revalidate_reply_candidate(self.publisher, self.intent, proof))
            legacy = {key: value for key, value in candidate.items() if key != "public_parent_comment"}
            self.publisher.read_public.side_effect = [self.public, self.parent]
            self.assertTrue(await revalidate_reply_candidate(self.publisher, self.intent, {**proof, "candidate": legacy}))
        self.publisher.read_public.side_effect = [self.public, {**self.parent, "body": "QQ号：不纳入上下文"}]
        public_candidate = await _verified_candidate(self.publisher, self.intent, self.notice, 100, include_parent=True)
        self.assertNotIn("public_parent_comment", public_candidate)

    async def test_mentions_need_exact_public_mid_and_unrelated_rows_are_rejected(self):
        from fat_fish.external_platform.bili_reply_candidates import _verified_candidate

        notice = {**self.notice, "root": "0"}
        top = {**self.public, "root": "0", "parent": "0", "body": "@bot typed by anyone"}
        for row in (None, top, {**top, "mentions": ["420"]}, {**top, "mentions": ["42"], "author": "43"},
                    {**top, "mentions": ["42"], "oid": "59"}, {**top, "mentions": ["42"], "visibility": 17}):
            self.publisher.read_public.return_value = row
            self.assertIsNone(await _verified_candidate(self.publisher, self.intent, notice, 100))
        self.publisher.read_public.return_value = {**top, "mentions": ["42"]}
        hit = await _verified_candidate(self.publisher, self.intent, notice, 100)
        self.assertEqual(hit["trigger"], "verified_mention")
        self.assertEqual(hit["thread_root"], "29")

    async def test_owned_top_level_comment_requires_exact_public_post_and_comment_author(self):
        from fat_fish.external_platform.bili_reply_candidates import revalidate_reply_candidate, verify_account_notice

        verify = "fat_fish.external_platform.bili_reply_candidates"
        for target, kind, number in (("https://www.bilibili.com/video/BV11TCgz8EFb", "video", 1),
                                      ("https://www.bilibili.com/opus/1234", "dynamic", 11)):
            with self.subTest(kind=kind):
                from fat_fish.integrations.bilibili_read import resolve

                reference = resolve(target)
                notice = {**self.notice, "uri": target, "oid": "5678", "type": number, "root": "0"}
                top = {**self.public, "type": number, "root": "0", "parent": "0", "mentions": []}
                evidence = {"source": {"url": target, "kind": kind, "native_id": reference.native_id},
                            "authentication": "anonymous", "metadata": {"author_id": "42", "aid": "5678",
                             "comment_target": {"type": number, "oid": "5678"}}}
                intent = CommentIntent(target, "5678", number, "read-only")
                self.publisher.read_public.return_value = top
                with patch(verify + "._reply_publisher", return_value=self.publisher), patch(
                    verify + ".read_target", new_callable=AsyncMock, return_value=json.dumps(evidence)
                ) as read, patch(verify + ".time.time", return_value=100):
                    proof = await verify_account_notice(notice)
                    self.assertEqual(proof["candidate"]["trigger"], "owned_post_comment")
                    self.assertEqual(proof["candidate"]["thread_root"], "29")
                    self.assertEqual(proof["candidate"]["comment_id"], "29")
                    self.assertTrue(await revalidate_reply_candidate(self.publisher, intent, proof))
                    read.assert_awaited_with(target, public_only=True)
                    self.publisher.read_public.return_value = {**top, "author": "43"}
                    self.assertIsNone(await verify_account_notice(notice))
                    self.publisher.read_public.return_value = {**top, "mentions": ["42"]}
                    self.assertEqual((await verify_account_notice(notice))["candidate"]["trigger"], "verified_mention")
                    self.publisher.read_public.return_value = top
                    evidence["metadata"]["author_id"] = "43"
                    read.return_value = json.dumps(evidence)
                    self.assertIsNone(await verify_account_notice(notice))
                    self.assertFalse(await revalidate_reply_candidate(self.publisher, intent, proof))


    async def test_verified_native_mention_keeps_read_request_when_no_separator_follows_label(self):
        from fat_fish.external_platform.bili_reply_candidates import (
            _verified_candidate, classify_reply_mention, revalidate_reply_candidate,
        )

        requested = "你觉得热评里最好笑的是哪条？"
        label = "小鲸鱼"
        publisher = SimpleNamespace(account="42", read_public=AsyncMock())
        for separator in ("", " ", "\u200b", "，"):
            with self.subTest(separator=separator):
                publisher.read_public.return_value = {
                    **self.public, "created": 98, "body": f"@{label}{separator}{requested}",
                    "mentions": ["42"], "mention_names": {"42": label},
                }
                candidate = await _verified_candidate(publisher, self.intent, self.notice, 100)
                self.assertEqual(candidate["text"], requested)
                self.assertTrue(candidate["native_prefix_removed"])
                with patch("fat_fish.external_platform.bili_reply_candidates.time.time", return_value=100):
                    self.assertTrue(await revalidate_reply_candidate(publisher, self.intent, {
                        "candidate": candidate, "notice": self.notice,
                    }))

        publisher.read_public.return_value.update(body=f"@{label}{requested}", mentions=["42", "43"],
                                                  mention_names={"42": label, "43": label + "你觉得"})
        candidate = await _verified_candidate(publisher, self.intent, self.notice, 100)
        self.assertNotIn("native_prefix_removed", candidate)
        context = SimpleNamespace(get_using_provider_async=AsyncMock())
        self.assertIsNone(await classify_reply_mention(context, "verified-owner-origin", {
            "target": self.intent.target, "candidate": candidate,
        }))
        context.get_using_provider_async.assert_not_awaited()

    async def test_mention_model_selects_only_verified_public_samples(self):
        from dataclasses import asdict
        from fat_fish.external_platform.bili_reply_candidates import classify_reply_mention, read_mention_context
        from fat_fish.integrations.bilibili_read import resolve

        reference = resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        coords = {"oid": "123", "comment_type": 1}
        candidate = {"trigger": "verified_mention", "truncated": False,
                     "text": "它底下那句最戳你的是哪条，讲两句？"}
        proof = {"target": reference.url, "candidate": candidate, **coords,
                 "notice": {"author": "private-fixture-must-not-enter-model"}, "public_title": "公开标题"}
        target = {"oid": "123", "type": 1}
        document = {"source": asdict(reference), "authentication": "anonymous", "metadata": {"aid": "123"},
                    "comments": {"status": "sampled", "comment_target": target, "authentication": "anonymous",
                                 "items": [{"text": "经过核验的公开热评"}]}}
        focused = AsyncMock(return_value=json.dumps(document, ensure_ascii=False))
        answer = {"action": "read", "fields": ["comments"], "part": 1}
        chat = AsyncMock(return_value=SimpleNamespace(completion_text=json.dumps(answer)))
        core = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=chat)))
        intent = await classify_reply_mention(core, "verified-owner-origin", proof)
        self.assertEqual(intent, answer)
        chat_args = chat.await_args.kwargs
        self.assertEqual(json.loads(chat_args["prompt"]), {
            "已核验原生提及": candidate["text"], "投稿类型": "video", "公开投稿标题": "公开标题",
        })
        self.assertEqual(chat_args["contexts"], [])
        self.assertIsNone(chat_args["func_tool"])
        with patch("fat_fish.external_platform.bili_reply_candidates.focused_video_read", focused):
            for value in ({"action": "ordinary"}, {"action": "publish"}, {**answer, "target": "https://example.com"},
                          {**answer, "fields": ["comments", "subtitles", "danmaku"]},
                          {**answer, "fields": ["body", "comments"]}, {**answer, "part": True}):
                self.assertIsNone(await read_mention_context(reference.url, proof, AsyncMock(return_value=True),
                                                              intent=value, coords=coords, allow_fetch=lambda: True))
            focused.assert_not_awaited()
            evidence = await read_mention_context(reference.url, proof, AsyncMock(return_value=True),
                                                  intent=intent, coords=coords, allow_fetch=lambda: True)
        self.assertEqual(evidence, {"kind": "video", "text": "经过核验的公开热评", "coverage": "public_comment_sample"})
        self.assertEqual(focused.await_args.args[1], {"comments"})
        self.assertIs(focused.await_args.kwargs["account_reads"], False)

    async def test_description_mention_reads_only_the_verified_anonymous_video_metadata(self):
        from dataclasses import asdict
        from fat_fish.external_platform.bili_reply_candidates import classify_reply_mention, read_mention_context
        from fat_fish.integrations.bilibili_read import resolve

        reference = resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        coords = {"oid": "123", "comment_type": 1}
        text = "你能看到简介里的任务不？能的话做一下试试。"
        proof = {"target": reference.url, **coords,
                 "candidate": {"trigger": "verified_mention", "truncated": False, "text": text}}
        intent = {"action": "read", "fields": ["description"], "part": 1}
        chat = AsyncMock(return_value=SimpleNamespace(completion_text=json.dumps(intent)))
        core = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=chat)))
        self.assertEqual(await classify_reply_mention(core, "verified-origin", proof), intent)
        self.assertIsNone(chat.await_args.kwargs["func_tool"])
        self.assertIn("简介", chat.await_args.kwargs["system_prompt"])

        prose = "请口头猜一下纸条是什么。站外地址 https://example.invalid/task\n" + "例" * 1000
        document = {"source": asdict(reference), "status": "partial", "authentication": "anonymous",
                    "metadata": {"aid": "123"}, "description": prose, "text": "无关字幕"}
        read = AsyncMock(return_value=json.dumps(document))
        unavailable = {"reason": "mention_evidence_unavailable", "unavailable": ["description"]}
        with patch("fat_fish.integrations.bilibili_read.read_target", read), patch(
            "fat_fish.integrations.bilibili_read.read_public_video_subtitle_part", AsyncMock(),
        ) as other_reader:
            async def fetch(fetch_allowed=True):
                return await read_mention_context(reference.url, proof, AsyncMock(return_value=True),
                                                  intent=intent, coords=coords, allow_fetch=lambda: fetch_allowed)

            result = await fetch()
            read.assert_awaited_once_with(reference.url, public_only=True)
            self.assertEqual(result["coverage"], "public_video_description")
            self.assertLessEqual(len(result["text"].encode()), 1600)
            self.assertIn("请口头猜一下纸条是什么", result["text"])
            self.assertNotIn("example.invalid", result["text"])
            self.assertNotIn("无关字幕", result["text"])
            self.assertEqual(await fetch(False), unavailable)
            read.assert_awaited_once()
            for invalid in ({"metadata": {"aid": "999"}}, {"authentication": "verified_bot"}, {"description": ""},
                            {"source": asdict(resolve("https://www.bilibili.com/video/BV1i24P6rEmt"))}):
                read.return_value = json.dumps({**document, **invalid})
                self.assertEqual(await fetch(), unavailable)
            other_reader.assert_not_awaited()

    async def test_native_mention_classification_logs_only_typed_failure_reason(self):
        from fat_fish.external_platform.bili_reply_candidates import classify_reply_mention

        proof = {"target": "https://www.bilibili.com/video/BV11TCgz8EFb",
                 "candidate": {"trigger": "verified_mention", "text": "可以说说简介里的题目吗"}}
        provider = SimpleNamespace(text_chat=AsyncMock())
        core = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=provider))
        outcomes = (("provider_error", OSError("异常正文不入日志")),
                    ("model_timeout", TimeoutError("异常正文不入日志")),
                    ("invalid_schema", SimpleNamespace(completion_text="模型原文不入日志")))
        for reason, value in outcomes:
            with self.subTest(reason=reason), self.assertLogs("fat_fish.external_platform.bili_reply_candidates") as log:
                provider.text_chat.side_effect = (value,)
                self.assertIsNone(await classify_reply_mention(core, "verified-origin", proof))
                self.assertIn(reason, log.output[0])
                self.assertNotIn("不入日志", log.output[0])
        core.get_using_provider_async.return_value = None
        with self.assertLogs("fat_fish.external_platform.bili_reply_candidates") as log:
            self.assertIsNone(await classify_reply_mention(core, "verified-origin", proof))
        self.assertIn("model_unavailable", log.output[0])

    async def test_mention_uses_bounded_anonymous_subtitles_with_end_cues(self):
        from dataclasses import asdict
        from fat_fish.external_platform.bili_reply_candidates import read_mention_context
        from fat_fish.integrations.bilibili_read import project_subtitle_track, resolve

        reference = resolve("https://www.bilibili.com/video/BV11TCgz8EFb")
        coords = {"oid": "123", "comment_type": 1}
        proof = {"target": reference.url, **coords, "candidate": {"trigger": "verified_mention", "truncated": False,
                 "text": "请根据这条视频实际读到的字幕，解释一下结尾为什么好笑。"}}
        intent = {"action": "read", "fields": ["subtitles"], "part": 1}
        track = project_subtitle_track({"body": [
            {"from": i, "to": i + 1, "content": f"第{i + 1}句"}
            for i in range(10)
        ]}, "zh")
        document = {"source": asdict(reference), "authentication": "anonymous", "metadata": {"aid": "123"},
                    "subtitles": {"status": "sampled", "part": 1, "authentication": "anonymous", **track}}
        focused = AsyncMock(return_value=json.dumps(document))
        with patch("fat_fish.external_platform.bili_reply_candidates.focused_video_read", focused):
            context = await read_mention_context(reference.url, proof, AsyncMock(return_value=True),
                                                 intent=intent, coords=coords, allow_fetch=lambda: True)
            self.assertEqual(context["coverage"], "public_subtitle_sample")
            self.assertIn("9.00–10.00 秒：第10句", context["text"])
            self.assertEqual(len(context["text"].splitlines()), 6)
            self.assertIs(focused.await_args.kwargs["account_reads"], False)

            document["subtitles"]["authentication"] = "verified_bot"
            focused.return_value = json.dumps(document)
            unavailable = await read_mention_context(reference.url, proof, AsyncMock(return_value=True),
                                                     intent=intent, coords=coords, allow_fetch=lambda: True)
            self.assertEqual(unavailable, {"reason": "mention_evidence_unavailable", "unavailable": ["subtitles"]})


class AutonomousReplyDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_generated_reply_dispatch_uses_exact_thread_and_settles_only_public_receipt(self):
        import time
        from fat_fish.external_platform.autonomous_comments import AutonomousComments
        from fat_fish.external_platform.bili_reply_candidates import _verified_candidate
        from fat_fish.external_platform.dsh_evidence import DshEvidenceSummarizer
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        stamp = int(time.time())
        target = "https://www.bilibili.com/opus/1234"
        intent = CommentIntent(target, "5678", 11, "read-only")
        notice = {"reply": "29", "root": "28", "author": "44", "time": stamp}
        incoming = {"oid": "5678", "type": 11, "reply": "29", "root": "28", "parent": "28",
                    "author": "44", "visibility": 0, "body": "你是在说故事的结尾吗？", "created": stamp}
        parent = {**incoming, "reply": "28", "root": "0", "parent": "0", "author": "42",
                  "body": "忙完还有新消息，那一刻特别想下班。"}
        draft = "是结尾那条突然弹出的新任务，看得人好想下班。"
        reply = {**incoming, "reply": "60", "parent": "29", "author": "42", "body": draft}
        for outcome in ("succeeded", "unknown"):
            with self.subTest(outcome=outcome), TemporaryDirectory() as folder:
                path = Path(folder)
                cli = path / "bili.mjs"
                cli.touch()
                settings = SimpleNamespace(path=path / "policy.db",
                                           apply=lambda _: SimpleNamespace(revision=7, enabled=True, mode="full"),
                                           replies=lambda: {"stranger_replies_per_7d": 3, "authors": []})
                service = AutonomousComments(path / "ledger.db", settings)
                message = SimpleNamespace(conversation=SimpleNamespace(storage_key="owner-room"),
                                          sender=SimpleNamespace(subject="owner-account"))

                async def read_public(query, native_id):
                    self.assertEqual((query.target, query.oid, query.comment_type), (target, "5678", 11))
                    return {"28": parent, "29": incoming, "60": reply if outcome == "succeeded" else None}[native_id]

                async def send(proposed, authorize):
                    self.assertEqual((proposed.root, proposed.parent, proposed.body), ("28", "29", draft))
                    await asyncio.to_thread(authorize, "42")
                    reply["created"] = int(time.time())
                    return "60"

                publisher = SimpleNamespace(account="42", submit=AsyncMock(side_effect=send),
                                            read_public=AsyncMock(side_effect=read_public))
                candidate = await _verified_candidate(publisher, intent, notice, stamp, include_parent=True)
                runner = DshEvidenceSummarizer(None, model="fixture")
                with patch.object(runner, "_complete", AsyncMock(return_value=json.dumps({"reply": draft}))) as model:
                    self.assertEqual(await runner.suggest_reply(None, candidate, AsyncMock(return_value=True)), draft)
                    self.assertIn(parent["body"], model.await_args.args[1])
                env = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": folder,
                       "FFA_BILI_BOT_UID": "42", "FFA_BILI_ENABLE_COMMENT_PUBLICATION": "1"}
                with patch.dict("os.environ", env), patch(
                    "fat_fish.external_platform.autonomous_comments.WhaleCommentPublisher", return_value=publisher,
                ), patch("fat_fish.external_platform.bili_poller.WhalePrivateReader.bot_follows",
                         AsyncMock(return_value=False)):
                    tasks = OwnerReadTasks(path / "tasks.db", lambda: None, lambda: {}, autonomous_comments=service)
                    tasks.store.authorizes_effect = lambda _: True
                    proof = {"candidate": candidate, "notice": notice, "target": target,
                             "author": "42", "oid": "5678", "comment_type": 11}
                    lease = SimpleNamespace(payload={"account_reply": 7, "principal": "owner"}, checkpoint={
                        "notices": [notice], "reply_proof": proof, "reply_context": None, "reply_text": draft,
                    })
                    result = await tasks._account_reply_slice(lease, message, None, lambda: True)
                    self.assertEqual(result.document, {"status": "done"})
                    repeated = await tasks._account_reply_slice(lease, message, None, lambda: True)
                    self.assertEqual(repeated.document["skipped"], {"reply_already_recorded": 1})
                publisher.submit.assert_awaited_once()
                ledger = PublicationStore(service.operations)
                self.assertEqual(ledger.has_unresolved_comments("42"), outcome == "unknown")
                self.assertEqual(bool(ledger.due_experiences()), outcome == "succeeded")

    async def test_changed_proof_does_not_claim_and_unknown_never_replays(self):
        from os import environ
        from fat_fish.external_platform.autonomous_comments import AutonomousComments

        with TemporaryDirectory() as folder:
            directory = Path(folder)
            cli = directory / "bili.mjs"
            cli.touch()
            options = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_BOT_UID": "42",
                       "FFA_BILI_ENABLE_COMMENT_PUBLICATION": "1"}
            settings = SimpleNamespace(path=directory / "policy.db",
                                       apply=lambda _: SimpleNamespace(revision=7, enabled=True, mode="full"),
                                       replies=lambda: {"stranger_replies_per_7d": 3, "authors": []})
            service = AutonomousComments(directory / "ledger.db", settings)

            async def send(intent, authorize):
                self.assertEqual((intent.root, intent.parent), ("20", "25"))
                await asyncio.to_thread(authorize, "42")
                return "67"

            publisher = SimpleNamespace(account="42", submit=AsyncMock(side_effect=send),
                                        read_public=AsyncMock(return_value=None))
            candidate = {"thread_root": "20", "comment_id": "25", "trigger": "direct_reply"}
            proof = {"candidate": candidate, "notice": {"author": "46"}}
            event = SimpleNamespace(conversation=SimpleNamespace(storage_key="conversation"),
                                    sender=SimpleNamespace(subject="owner-sender"))
            coords = {"oid": "81", "comment_type": 11}
            url = "https://www.bilibili.com/opus/1234"
            with patch.dict(environ, options), patch(
                "fat_fish.external_platform.autonomous_comments.WhaleCommentPublisher", return_value=publisher
            ), patch("fat_fish.external_platform.autonomous_comments.revalidate_reply_candidate",
                     AsyncMock(side_effect=[False, True, True])):
                async def execute():
                    return await service.submit_reply(event, "owner", url, coords, proof,
                                                      "谢谢你的细节补充", 7, lambda: True)

                self.assertEqual(await execute(), {"state": "evidence_changed"})
                publisher.submit.assert_not_awaited()
                unknown = await execute()
                self.assertEqual(unknown["state"], "unknown")
                self.assertEqual(await execute(), {"state": "not_claimed"})
                publisher.submit.assert_awaited_once()
                self.assertTrue(PublicationStore(service.operations).has_unresolved_comments("42"))


class FavoritePublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_unknown_blocks_further_writes_and_can_reconcile_exact_membership(self):
        from fat_fish.external_platform.video_interaction_publication import FavoriteIntent, VideoInteractionPublication

        url = "https://www.bilibili.com/video/BV1FAke00000"
        intent = FavoriteIntent(url, "80", "74", "保留这个资料作为未来查阅")
        allowed = [True]
        owner = lambda: allowed[0]
        with TemporaryDirectory() as root:
            ledger = PublicationStore(Path(root) / "ledger.db", clock=lambda: 100)

            async def network(saved, authorize):
                self.assertEqual(saved, intent)
                await asyncio.to_thread(authorize)
                raise OSError("simulated response lost")

            writer = SimpleNamespace(account="42", add=AsyncMock(side_effect=network),
                                     membership=AsyncMock(return_value={"status": "absent"}))
            favorites = VideoInteractionPublication(ledger, writer, "bilibili_favorite")
            state = await favorites.add("owner", "event", intent, authorize=owner)
            self.assertEqual(state["status"], "unknown")
            self.assertEqual(await favorites.add("owner", "retry", intent, authorize=owner), {"status": "not_claimed"})
            writer.add.assert_awaited_once()
            args = "owner", state["operation"], state["version"], state["fingerprint"]
            writer.membership.return_value = {"status": "present", "target": url, "folder": "75"}
            self.assertEqual(await favorites.reconcile(*args, folder="74", authorize=owner), "unknown")
            writer.membership.return_value = {"status": "present", "target": url, "folder": "74"}
            allowed[0] = False
            with self.assertRaises(PermissionError):
                await favorites.reconcile(*args, folder="74", authorize=owner)
            allowed[0] = True
            self.assertEqual(await favorites.reconcile(*args, folder="75", authorize=owner), "unknown")
            self.assertEqual(await favorites.reconcile(*args, folder="74", authorize=owner), "succeeded")
            self.assertEqual(await favorites.reconcile(*args, folder="75", authorize=owner), "unknown")
            self.assertEqual(await favorites.add("owner", "different-event", intent, authorize=owner),
                             {"status": "not_claimed"})
            writer.add.assert_awaited_once()

    async def test_after_crash_marks_only_unapproved_preflight_as_unsubmitted(self):
        from fat_fish.external_platform.video_interaction_publication import VideoInteractionPublication

        now = [100]
        with TemporaryDirectory() as root:
            ledger = PublicationStore(Path(root) / "ledger.db", clock=lambda: now[0])
            authorizes = lambda: True
            payload = {"kind": "bilibili_favorite", "account": "42", "target": "https://www.bilibili.com/video/BV1FAke00000",
                       "aid": "80", "folder": "74", "reason": "测试收藏理由足够长"}
            version, digest = ledger.claim_video_interaction("owner", "before-auth", payload, authorize=authorizes)
            self.assertEqual(ledger.unresolved_video_interaction("owner", "42", "bilibili_favorite", "74"), ("before-auth", version, digest))
            self.assertIsNone(ledger.unresolved_video_interaction("owner", "42", "bilibili_favorite", "75"))
            self.assertEqual(ledger.oldest_unresolved_favorite("owner", "42"), ("before-auth", version, digest))
            self.assertIsNone(ledger.oldest_unresolved_favorite("owner", "43"))
            writer = SimpleNamespace(account="42", membership=AsyncMock())
            service = VideoInteractionPublication(ledger, writer, "bilibili_favorite")
            args = "owner", "before-auth", version, digest
            self.assertEqual(await service.reconcile(*args, folder="74", authorize=authorizes), "unknown")
            now[0] = 161
            self.assertEqual(await service.reconcile(*args, folder="74", authorize=authorizes), "not_submitted")
            self.assertFalse(ledger.remember_submission(*args, native_id="80", account="42", submitted_at=161))
            writer.membership.assert_not_awaited()

    async def test_already_present_records_no_new_submission(self):
        from fat_fish.external_platform.video_interaction_publication import FavoriteIntent, VideoInteractionPublication

        intent = FavoriteIntent("https://www.bilibili.com/video/BV1FAke00000", "80", "74", "这是一段测试理由")
        with TemporaryDirectory() as root:
            ledger = PublicationStore(Path(root) / "ledger.db")
            writer = SimpleNamespace(account="42", add=AsyncMock(return_value="already_present"),
                                     membership=AsyncMock())
            favorites = VideoInteractionPublication(ledger, writer, "bilibili_favorite")
            result = await favorites.add("owner", "event", intent, authorize=lambda: True)
            self.assertEqual(result["status"], "already_present")
            self.assertIsNone(ledger.pending_submission("owner", "event", result["version"], result["fingerprint"]))
            self.assertEqual(ledger.operation_state("owner", "event", result["version"], result["fingerprint"]),
                             "not_submitted")
            writer.membership.assert_not_awaited()


class VideoLikePublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_affirmative_exact_like_receipt_settles_and_freeze_is_independent(self):
        from fat_fish.external_platform.video_interaction_publication import VideoInteractionPublication, VideoLikeIntent

        target = "https://www.bilibili.com/video/BV1FAke00000"
        intent = VideoLikeIntent(target, "80")
        with TemporaryDirectory() as root:
            ledger = PublicationStore(Path(root) / "ledger.db", clock=lambda: 100)

            async def send(_, authorize):
                await asyncio.to_thread(authorize)
                return "submitted"

            writer = SimpleNamespace(account="42", add=AsyncMock(side_effect=send),
                                     membership=AsyncMock(return_value={"status": "unconfirmed", "target": target}))
            likes = VideoInteractionPublication(ledger, writer, "bilibili_video_like")
            response = await likes.add("owner", "like-event", intent, authorize=lambda: True)
            self.assertEqual(response["status"], "unknown")
            pending = ledger.unresolved_video_interaction("owner", "42", "bilibili_video_like", None)
            self.assertEqual(pending, ("like-event", response["version"], response["fingerprint"]))
            self.assertEqual(await likes.add("owner", "repeat", intent, authorize=lambda: True), {"status": "not_claimed"})
            self.assertIsNotNone(ledger.claim_video_interaction("owner", "favorite", {
                "kind": "bilibili_favorite", "account": "42", "target": target, "folder": "74",
            }, authorize=lambda: True))
            self.assertEqual(await likes.reconcile("owner", *pending, folder=None, authorize=lambda: True), "unknown")
            writer.membership.return_value = {"status": "present", "target": target}
            self.assertEqual(await likes.reconcile("owner", *pending, folder=None, authorize=lambda: True), "succeeded")
            writer.add.assert_awaited_once()


class DynamicLikePublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_revalidates_public_item_without_account_before_launching_write(self):
        from fat_fish.external_platform.video_interaction_publication import DynamicLikeIntent, WhaleDynamicLikePublisher

        target = "https://www.bilibili.com/opus/9923451234567890123"
        intent = DynamicLikeIntent(target, "9923451234567890123")
        with TemporaryDirectory() as root:
            cli = Path(root) / "bili.mjs"
            cli.touch()
            publisher = WhaleDynamicLikePublisher(cli, root, "42")
            item = {"id_str": intent.dynamic_id, "type": "DYNAMIC_TYPE_WORD",
                    "modules": {"module_author": {"mid": 84}, "module_dynamic": {"desc": {"text": "公开动态"}}}}
            responses = [{"code": -352}, {"code": 0, "data": {"item": {**item, "id_str": "12"}}},
                         {"code": 0, "data": {"item": item}}]
            inspect = AsyncMock(side_effect=responses)
            submit = AsyncMock(return_value="submitted")
            with patch("fat_fish.external_platform.video_interaction_publication.WhalePublicDynamicReader",
                       return_value=SimpleNamespace(read=inspect)), patch.object(publisher, "_add_like", submit):
                for _ in range(2):
                    with self.assertRaisesRegex(NotSubmitted, "preflight"):
                        await publisher.add(intent, lambda: True)
                    submit.assert_not_awaited()
                self.assertEqual(await publisher.add(intent, lambda: True), "submitted")
                self.assertEqual(inspect.await_args.args, (intent.dynamic_id,))
                submit.assert_awaited_once()

    async def test_reconciliation_uses_dynamic_id_and_cannot_use_video_like_kind(self):
        from fat_fish.external_platform.video_interaction_publication import DynamicLikeIntent, VideoInteractionPublication

        target = "https://www.bilibili.com/opus/9923451234567890123"
        intent = DynamicLikeIntent(target, "9923451234567890123")
        with TemporaryDirectory() as root:
            ledger = PublicationStore(Path(root) / "ledger.db", clock=lambda: 100)

            async def send(_, authorize):
                await asyncio.to_thread(authorize)
                return "submitted"

            publisher = SimpleNamespace(account="42", add=AsyncMock(side_effect=send),
                                         membership=AsyncMock(return_value={"status": "absent", "target": target}))
            service = VideoInteractionPublication(ledger, publisher, "bilibili_dynamic_like")
            result = await service.add("owner", "dynamic-event", intent, authorize=lambda: True)
            self.assertEqual(result["status"], "unknown")
            pending = ledger.unresolved_video_interaction("owner", "42", "bilibili_dynamic_like", None)
            self.assertEqual(ledger.pending_submission("owner", *pending)[1], intent.dynamic_id)
            publisher.membership.return_value = {"status": "present", "target": target}
            video = VideoInteractionPublication(ledger, publisher, "bilibili_video_like")
            self.assertEqual(await video.reconcile("owner", *pending, folder=None, authorize=lambda: True), "unknown")
            self.assertEqual(await service.reconcile("owner", *pending, folder=None, authorize=lambda: True), "succeeded")
            publisher.add.assert_awaited_once()


class AutonomousLikePolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_partial_private_or_unbound_evidence_and_binds_public_fingerprint(self):
        from os import environ
        from fat_fish.external_platform.autonomous_likes import AutonomousLikes
        from fat_fish.external_platform.video_interaction_publication import (
            WhaleDynamicLikePublisher, public_dynamic_fingerprint,
        )

        url = "https://www.bilibili.com/opus/5656"
        raw = {"status": "complete", "authentication": "anonymous", "origin": "bot_exploration",
               "source": {"url": url, "native_id": "5656"}, "text": "本周开放铁路便民服务",
               "metadata": {"author_id": "84", "type": "DYNAMIC_TYPE_WORD"}}
        with TemporaryDirectory() as root:
            cli = Path(root) / "bili.mjs"
            cli.touch()
            service = AutonomousLikes(Path(root) / "actions.db",
                                      SimpleNamespace(apply=lambda _: SimpleNamespace(enabled=True, revision=7)))
            env = {"FFA_BILI_BOT_UID": "42", "FFA_BILI_ENABLE_LIKE_PUBLICATION": "1",
                   "FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": root}
            with patch.dict(environ, env):
                for data in ({**raw, "status": "partial"}, {**raw, "authentication": "verified_bot"},
                             {**raw, "origin": "request"}, {**raw, "source": {"url": url, "native_id": "60"}}):
                    self.assertIsNone(service.revision("owner", data))
                self.assertEqual(service.revision("owner", raw), 7)
                publisher = WhaleDynamicLikePublisher(cli, root, "42")
                changed = {"code": 0, "data": {"item": {"id_str": "5656", "type": "DYNAMIC_TYPE_WORD",
                            "modules": {"module_author": {"mid": 84}, "module_dynamic": {"desc": {"text": "正文已修改"}}}}}}
                inspect = AsyncMock(return_value=changed)
                send = AsyncMock()
                with patch("fat_fish.external_platform.video_interaction_publication.WhalePublicDynamicReader",
                           return_value=SimpleNamespace(read=inspect)), patch.object(publisher, "_add_like", send):
                    intent = service.intent(raw)
                    self.assertEqual(intent.evidence_digest, public_dynamic_fingerprint(raw))
                    with self.assertRaisesRegex(NotSubmitted, "preflight"):
                        await publisher.add(intent, lambda: True)
                    send.assert_not_awaited()


class CommentPublicationTests(unittest.IsolatedAsyncioTestCase):
    def test_video_autonomous_comment_requires_anonymous_completed_subtitle_and_generated_summary(self):
        from fat_fish.external_platform.autonomous_comments import public_video_commentable

        evidence = {"status": "complete", "authentication": "anonymous", "reading_mode": "public_subtitles",
                    "summary": {"status": "generated"}, "source": {"kind": "video"}, "metadata": {"aid": "5"}}
        self.assertTrue(public_video_commentable(evidence))
        for change in ({"status": "partial"}, {"authentication": "verified_bot"},
                       {"summary": {"status": "unavailable"}}, {"metadata": {"aid": "invalid"}}):
            with self.subTest(change=change):
                self.assertFalse(public_video_commentable({**evidence, **change}))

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

    async def test_nested_receipt_accepts_only_the_display_prefix_for_the_public_parent(self):
        self.approve()
        outgoing = {**self.row, "body": "回复 @某人 :fixture"}
        parent = {**self.row, "reply": "29", "parent": "28", "author": "51", "author_name": "某人"}
        self.publisher.read_public.side_effect = [outgoing, {**parent, "reply": "30"}]
        self.assertEqual(await self.dispatch(), "unknown")
        args = "owner", "operation", self.version, self.digest
        self.publisher.read_public.side_effect = [outgoing, {**parent, "author_name": "别人"}]
        self.assertEqual(await self.service.reconcile(*args, authorize=lambda: True), "unknown")
        self.publisher.read_public.side_effect = [outgoing, parent]
        self.assertEqual(await self.service.reconcile(*args, authorize=lambda: True), "succeeded")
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

    async def test_autonomous_reply_uses_seven_day_actor_quota_and_owner_exemption(self):
        from dataclasses import replace
        actor = "a" * 64

        def claim(operation, parent, limit=3):
            payload = comment_document(replace(self.intent, parent=parent), "42")
            result = self.ledger.claim_autonomous_comment(
                "owner", operation, payload, revision=5, authorize=lambda: True, reply_actor=actor,
                stranger_limit=limit,
            )
            if result:
                self.assertTrue(self.ledger.settle("owner", operation, *result, succeeded=True, evidence="fixture"))
            return result

        self.assertIsNotNone(claim("one", "81"))
        self.assertIsNotNone(claim("two", "82"))
        self.assertIsNotNone(claim("three", "83"))
        self.assertIsNone(claim("four", "84"))
        self.assertIsNotNone(claim("assistant-user", "84", 250))
        self.assertIsNotNone(claim("owner", "85", None))
        self.assertIsNone(claim("owner", "85", None))
        self.timeline[0] += 7 * 86400
        self.assertIsNotNone(claim("next-week", "86"))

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
