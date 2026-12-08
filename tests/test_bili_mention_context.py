import json
from dataclasses import asdict, replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.external_platform.bili_access import BiliAccessStore
from fat_fish.external_platform.bili_reply_candidates import (
    mention_actor_allowed, mention_requests_context, read_mention_context,
)
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.tasks.owner_reads import OwnerReadTasks


TARGET = "https://www.bilibili.com/opus/1234"
BOT = "42"
AUTHOR = "46"
CANDIDATE = {"comment_id": "25", "thread_root": "20", "trigger": "verified_mention",
             "text": "@肥鱼 这条动态讲了什么？", "truncated": False}
PROOF = {"candidate": CANDIDATE, "notice": {"author": AUTHOR}}


class MentionContextTests(unittest.IsolatedAsyncioTestCase):
    def test_actor_must_be_owner_explicitly_admitted_or_current_verified_mutual(self):
        provider = ProviderId("bilibili", "fixture")
        roles = {}
        slot = SimpleNamespace(enabled=True, provider=SimpleNamespace(bot=BOT))
        runtime = SimpleNamespace(connections={provider: slot}, identities=SimpleNamespace(
            resolve_principal=lambda account: ("p", roles.get(account.subject, Role.MEMBER))))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "policy.db"
            access = BiliAccessStore(path, BOT)
            self.assertFalse(mention_actor_allowed(runtime, path, BOT, PROOF))
            roles[AUTHOR] = Role.OWNER
            self.assertTrue(mention_actor_allowed(runtime, path, BOT, PROOF))
            roles.clear()
            revision = access.change(AUTHOR, "grant-dm", authorize_owner=lambda: True)
            self.assertFalse(mention_actor_allowed(runtime, path, BOT, PROOF))
            self.assertTrue(access.observe_relationship(AUTHOR, authenticated_bot=BOT, bot_follows=True,
                                                        peer_follows=False, revision=revision))
            self.assertFalse(mention_actor_allowed(runtime, path, BOT, PROOF))
            self.assertTrue(access.observe_relationship(AUTHOR, authenticated_bot=BOT, bot_follows=True,
                                                        peer_follows=True, revision=access.revision(AUTHOR)))
            self.assertTrue(mention_actor_allowed(runtime, path, BOT, PROOF))
            access.change(AUTHOR, "grant-read", authorize_owner=lambda: True)
            self.assertTrue(mention_actor_allowed(runtime, path, BOT, PROOF))
            access.change(AUTHOR, "revoke", authorize_owner=lambda: True)
            self.assertFalse(mention_actor_allowed(runtime, path, BOT, PROOF))

    def test_owner_renews_own_verified_watch_range_without_task_ids(self):
        from fat_fish.tasks.reply_watch import configure_reply_watch
        from fat_fish.tasks.store import TaskStore

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "900", ChatKind.PRIVATE, "owner", "owner")
        native = MessageEvent(room, Account(address, "owner"), "policy", 0, "")
        other_address = ProviderId("lark", "other")
        other = MessageEvent(Conversation(other_address, "900", ChatKind.PRIVATE, "owner", "owner"),
                             Account(other_address, "owner"), "other", 0, "")
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FFA_BILI_BOT_UID": BOT}):
            store = TaskStore(Path(directory) / "task.db", clock=lambda: 1_800_000_000)
            tasks = SimpleNamespace(store=store, authorized=lambda *_args, **_options: True,
                                    autonomous_comments=SimpleNamespace(revision=lambda: 7),
                                    summarizer=SimpleNamespace(suggest_reply=AsyncMock()),
                                    verified_reply_target=lambda *_: SimpleNamespace(
                                        target=TARGET, oid="81", comment_type=11))
            args = ("on", "Asia/Taipei", "11:00", "12:00", "2027-01-20T12:00:00+08:00")
            first = configure_reply_watch(tasks, native, "owner", (*args, "initial-proven-task"))
            with self.assertRaises(ValueError):
                configure_reply_watch(tasks, other, "owner", args)
            second = configure_reply_watch(tasks, native, "owner", args)
            self.assertEqual(second["config"]["targets"], first["config"]["targets"])
            self.assertEqual(second["revision"], first["revision"] + 1)
            configure_reply_watch(tasks, native, "owner", ("off",))
            with self.assertRaises(ValueError):
                configure_reply_watch(tasks, native, "owner", args)

    async def test_context_is_only_the_watched_complete_public_source(self):
        self.assertTrue(mention_requests_context({**CANDIDATE, "text": "@肥鱼 帮我总结一下"}))
        self.assertFalse(mention_requests_context({**CANDIDATE, "text": "@肥鱼 看一下这个视频再帮我点赞"}))
        self.assertFalse(mention_requests_context({**CANDIDATE, "text": "@肥鱼 这个视频总结得真好"}))
        evidence = {"source": asdict(resolve(TARGET)), "status": "complete", "authentication": "anonymous",
                    "body_available": True, "truncated": False, "text": "公开正文供上下文核验。"}
        provider = AsyncMock(return_value=json.dumps(evidence))
        allowed = AsyncMock(return_value=True)
        with patch("fat_fish.external_platform.bili_reply_candidates.read_target", provider):
            self.assertEqual(await read_mention_context(TARGET, PROOF, allowed),
                             {"kind": "dynamic", "text": evidence["text"]})
            provider.assert_awaited_once_with(TARGET, public_only=True)
            provider.return_value = json.dumps({**evidence, "status": "partial"})
            self.assertIsNone(await read_mention_context(TARGET, PROOF, allowed))
            allowed.side_effect = [True, False]
            self.assertIsNone(await read_mention_context(TARGET, PROOF, allowed))

    async def test_watch_starts_from_exact_public_link_without_internal_id(self):
        from fat_fish.tasks.reply_watch import configure_reply_watch, verify_reply_watch_links
        from fat_fish.tasks.store import TaskStore

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "900", ChatKind.PRIVATE, "owner", "owner")
        native = MessageEvent(room, Account(address, "owner"), "policy", 0, "")
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FFA_BILI_BOT_UID": BOT}):
            store = TaskStore(Path(directory) / "task.db", clock=lambda: 1_800_000_000)
            tasks = SimpleNamespace(
                store=store, authorized=lambda *_args, **_options: True,
                autonomous_comments=SimpleNamespace(revision=lambda: 7),
                summarizer=SimpleNamespace(suggest_reply=AsyncMock()),
            )
            args = ("on", "Asia/Taipei", "11:00", "12:00", "2027-01-20T12:00:00+08:00", TARGET)
            result = {"source": asdict(resolve(TARGET)), "status": "partial", "authentication": "anonymous",
                      "metadata": {"comment_target": {"oid": "81", "type": 11}}}
            probe = AsyncMock(return_value=json.dumps(result))
            with patch("fat_fish.tasks.reply_watch.read_target", probe):
                with self.assertRaises(ValueError):
                    configure_reply_watch(tasks, native, "owner", args)
                verified = await verify_reply_watch_links(tasks, native, "owner", args)
                probe.assert_awaited_once_with(TARGET, public_only=True)
                plan = configure_reply_watch(tasks, native, "owner", args, verified_targets=verified)
                self.assertEqual(plan["config"]["targets"], [{"target": TARGET, "oid": "81", "comment_type": 11}])
                probe.reset_mock()
                with self.assertRaises(ValueError):
                    await verify_reply_watch_links(tasks, native, "owner", (*args[:-1], TARGET + "?p=1"))
                probe.assert_not_awaited()
                tasks.authorized = lambda *_args, **_options: False
                with self.assertRaises(PermissionError):
                    await verify_reply_watch_links(tasks, native, "owner", args)
                probe.assert_not_awaited()

    async def test_explicit_thread_uses_exact_original_root_and_no_other_fanout(self):
        question = {**PROOF, "candidate": {**CANDIDATE, "text": "@肥鱼 帮我看一下这条楼中楼有哪些回复"}}
        page = {"source": asdict(resolve(TARGET)), "status": "sampled", "authentication": "anonymous",
                "root": "20", "comment_target": {"oid": "81", "type": 11},
                "items": [{"id": "25", "text": "第一个公开样本"}, {"id": "26", "text": "第二个公开样本"}]}
        tool = AsyncMock(return_value=page)
        with patch("fat_fish.external_platform.bili_reply_candidates.read_target_thread", tool):
            answer = await read_mention_context(TARGET, question, AsyncMock(return_value=True),
                                                coords={"oid": "81", "comment_type": 11}, allow_fetch=lambda: True)
            tool.assert_awaited_once_with(TARGET, "81", "20", page=1, comment_type=11)
            self.assertEqual(answer, {"kind": "dynamic", "text": "第一个公开样本\n第二个公开样本",
                                      "coverage": "public_thread_sample"})
            tool.return_value = {**page, "root": "23"}
            result = await read_mention_context(TARGET, question, AsyncMock(return_value=True),
                                                coords={"oid": "81", "comment_type": 11}, allow_fetch=lambda: True)
            self.assertEqual(result, {"reason": "mention_evidence_unavailable", "unavailable": ["thread"]})

    async def test_requested_danmaku_is_only_public_focused_part_sample(self):
        target = "https://www.bilibili.com/video/BV1234567890"
        question = {**PROOF, "candidate": {**CANDIDATE, "text": "@肥鱼 第2P弹幕有什么？"}}
        sample = {"source": asdict(resolve(target)), "status": "partial", "authentication": "anonymous",
                  "metadata": {"aid": "81"}, "danmaku": {"status": "sampled", "part": 2, "items": [{"text": "弹幕样本"}]}}
        tool = AsyncMock(return_value=json.dumps(sample))
        with patch("fat_fish.external_platform.bili_reply_candidates.focused_video_read", tool):
            answer = await read_mention_context(target, question, AsyncMock(return_value=True),
                                                coords={"oid": "81", "comment_type": 1}, allow_fetch=lambda: True)
            self.assertEqual(tool.await_args.args, (target, {"danmaku"}, 2))
            self.assertIs(tool.await_args.kwargs["account_reads"], False)
            self.assertEqual(answer, {"kind": "video", "text": "弹幕样本", "coverage": "public_danmaku_sample"})

    async def test_two_public_categories_share_bound_read_and_label_unavailable_evidence(self):
        target = "https://www.bilibili.com/video/BV1234567890"
        question = {**PROOF, "candidate": {**CANDIDATE, "text": "@肥鱼 评论和弹幕有什么？"}}
        coords = {"oid": "81", "comment_type": 1}
        rows = [{"text": f"样本 {index}"} for index in range(8)]
        sample = {"source": asdict(resolve(target)), "status": "partial", "authentication": "anonymous",
                  "metadata": {"aid": "81"},
                  "comments": {"status": "sampled", "authentication": "anonymous",
                               "comment_target": {"oid": "81", "type": 1}, "items": rows},
                  "danmaku": {"status": "sampled", "part": 1, "items": rows}}
        tool = AsyncMock(return_value=json.dumps(sample))
        with patch("fat_fish.external_platform.bili_reply_candidates.focused_video_read", tool):
            result = await read_mention_context(target, question, AsyncMock(return_value=True),
                                                coords=coords, allow_fetch=lambda: True)
            self.assertEqual(tool.await_args.args, (target, {"comments", "danmaku"}, 1))
            self.assertIs(tool.await_args.kwargs["account_reads"], False)
            self.assertEqual(result["coverage"], "public_mixed_sample")
            self.assertEqual(result["observed"], ["comments", "danmaku"])
            self.assertEqual(result["unavailable"], [])
            self.assertEqual([len(text.splitlines()) for text in json.loads(result["text"]).values()], [3, 3])
            tool.return_value = json.dumps({**sample, "danmaku": {"status": "unavailable"}})
            partial = await read_mention_context(target, question, AsyncMock(return_value=True),
                                                 coords=coords, allow_fetch=lambda: True)
            self.assertEqual(partial["observed"], ["comments"])
            self.assertEqual(partial["unavailable"], ["danmaku"])
            tool.reset_mock()
            overscope = {**PROOF, "candidate": {**CANDIDATE, "text": "@肥鱼 评论、弹幕和字幕有什么？"}}
            skipped = await read_mention_context(target, overscope, AsyncMock(return_value=True),
                                                 coords=coords, allow_fetch=lambda: True)
            self.assertEqual(skipped, {"reason": "mention_evidence_budget",
                                       "unavailable": ["comments", "danmaku", "subtitles"]})
            tool.assert_not_awaited()

    async def test_queued_reply_uses_verified_thread_and_rechecks_revoked_actor(self):
        address = ProviderId("qq", "fixture")
        room = Conversation(address, "900", ChatKind.PRIVATE, "owner", "owner")
        first = MessageEvent(room, Account(address, "owner"), "read", 0, "")
        runtime = SimpleNamespace(connections={}, authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        suggest = AsyncMock(return_value="这条动态记录了一次公开观察。")
        publish = AsyncMock(return_value={"state": "succeeded"})
        context = {"kind": "dynamic", "text": "这里是公开的阅读证据。"}
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": BOT}):
            path = Path(folder)
            access = BiliAccessStore(path / "ffa-external-policy.db", BOT)
            tasks = OwnerReadTasks(path / "task.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}},
                                   summarizer=SimpleNamespace(suggest_reply=suggest),
                                   autonomous_comments=SimpleNamespace(revision=lambda: 7, submit_reply=publish))
            parent = tasks.submit(first, "owner", TARGET)
            lease = tasks.store.claim(15)
            tasks.store.finish(lease, state="succeeded", document={
                "source": {"kind": "dynamic", "url": TARGET},
                "metadata": {"comment_target": {"oid": "81", "type": 11}},
            })
            executor = tasks.scheduler.executor
            sample = AsyncMock(return_value={"status": "sampled", "proofs": [PROOF]})
            with patch("fat_fish.external_platform.bili_reply_candidates.read_reply_candidates", sample), patch(
                    "fat_fish.external_platform.bili_reply_candidates.read_mention_context", AsyncMock(return_value=context)):
                access.change(AUTHOR, "grant-read", authorize_owner=lambda: True)
                denied = tasks.submit_reply_candidates(replace(first, message_id="auto-1"), "owner", parent, autonomous=True)
                for _ in range(3):
                    self.assertTrue(await executor.run_once())
                self.assertEqual(suggest.await_args.args[1], {**CANDIDATE, "context": context})
                access.change(AUTHOR, "revoke", authorize_owner=lambda: True)
                self.assertTrue(await executor.run_once())
                self.assertEqual(tasks.status(first, "owner", denied)["result"], {"status": "revoked"})
                publish.assert_not_awaited()
                access.change(AUTHOR, "grant-read", authorize_owner=lambda: True)
                accepted = tasks.submit_reply_candidates(replace(first, message_id="auto-2"), "owner", parent, autonomous=True)
                for _ in range(4):
                    self.assertTrue(await executor.run_once())
                self.assertEqual(tasks.status(first, "owner", accepted)["result"], {"state": "succeeded"})
                self.assertEqual(publish.await_args.args[2:5], (TARGET, {"oid": "81", "comment_type": 11}, PROOF))
                self.assertEqual(publish.await_count, 1)

    async def test_account_notification_rechecks_owner_mention_admission_at_publication(self):
        address = ProviderId("qq", "fixture")
        room = Conversation(address, "900", ChatKind.PRIVATE, "owner", "owner")
        message = MessageEvent(room, Account(address, "owner"), "notice", 0, "")
        runtime = SimpleNamespace(connections={}, authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        propose = AsyncMock(return_value="只依据同一条动态的公开正文。")
        publish = AsyncMock()
        service = SimpleNamespace(revision=lambda: 7, target_allowed=lambda _: True,
                                  reply_recorded=lambda *_: False, submit_reply=publish)
        proof = {**PROOF, "target": TARGET, "author": "42", "oid": "81", "comment_type": 11,
                 "public_title": "公开动态标题"}
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": BOT}):
            tasks = OwnerReadTasks(Path(folder) / "reads.db", lambda: runtime, dict,
                                   summarizer=SimpleNamespace(suggest_reply=propose), autonomous_comments=service)
            access = BiliAccessStore(Path(folder) / "ffa-external-policy.db", BOT)
            access.change(AUTHOR, "grant-read", authorize_owner=lambda: True)
            seed = {"room": room.storage_key, "sender": message.sender.subject, "message": message.message_id,
                    "principal": "owner", "platform_account": tasks._platform_account(), "since": 0,
                    "account_reply": 7, "target": None}
            tasks.store.submit(tasks.namespace(message, "owner"), message.event_id, seed, priority=3,
                               expires=tasks.store.clock() + 60)
            with patch("fat_fish.external_platform.bili_reply_candidates.account_reply_notices",
                       AsyncMock(return_value=({"time": 1},))), patch(
                "fat_fish.external_platform.bili_reply_candidates.verify_account_notice", AsyncMock(return_value=proof)
            ), patch("fat_fish.external_platform.bili_reply_candidates.read_mention_context",
                     AsyncMock(return_value={"kind": "dynamic", "text": "同一动态的公开正文。"})):
                for _ in range(4):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                material = propose.await_args.args[1]
                self.assertEqual(material["public_title"], "公开动态标题")
                self.assertEqual(material["context"]["text"], "同一动态的公开正文。")
                access.change(AUTHOR, "revoke", authorize_owner=lambda: True)
                self.assertTrue(await tasks.scheduler.executor.run_once())
            publish.assert_not_awaited()
