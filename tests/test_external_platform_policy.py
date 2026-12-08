import unittest

from fat_fish.external_platform.policy import Admission, Channel, Destination, Role, may_dm, resolve_share


class ExternalPolicyTests(unittest.TestCase):
    def test_dm_technical_reach_does_not_grant_role_or_proactive_contact(self):
        peer = Admission(authenticated=True)
        self.assertEqual(peer.role, Role.VISITOR)
        self.assertFalse(may_dm(peer, conversation_granted=True, reachable=True, proactive=True))
        self.assertFalse(may_dm(peer, conversation_granted=False, reachable=True, proactive=False))
        self.assertEqual(Admission(authenticated=True, verified_mutual=True).role, Role.ADMITTED)
        self.assertEqual(Admission(authenticated=True, verified_mutual=True, revoked=True).role, Role.VISITOR)

    def test_share_refuses_fallback(self):
        actor = Admission(authenticated=True, explicit_grant=True)
        owner = Destination("owner", Channel.QQ, "owner-room", True, True, True)
        peer = Destination("peer", Channel.BILIBILI_DM, "peer-mid", True, True, True)
        with self.assertRaises(PermissionError):
            resolve_share(actor=actor, recipient="peer", channel=Channel.QQ, destination=owner)
        with self.assertRaises(PermissionError):
            resolve_share(actor=actor, recipient="peer", channel=Channel.QQ, destination=peer)
        self.assertEqual(resolve_share(actor=actor, recipient="peer", channel=Channel.BILIBILI_DM,
                                       destination=peer), "peer-mid")


class ReadGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_revoked_authorization_prevents_evidence_delivery(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from fat_fish.external_platform.gateway import ReadGateway, ReadRequest

        authorize = AsyncMock(side_effect=[True, False])
        read = AsyncMock(return_value="private evidence")
        gateway = ReadGateway(authorize)
        gateway.register("fixture", SimpleNamespace(read_target=read))
        with self.assertRaises(PermissionError):
            await gateway.read(ReadRequest("fixture", "room", "target"))
        read.assert_awaited_once_with("target")

    async def test_dedicated_route_remains_claimed_when_disabled_or_missing_capability(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.gateway import ReadCapability, ReadGateway, ReadReference, ReadRequest

        account_url = "https://platform.example/watch/one"
        second_url = "https://other.example/post/two"
        account_read, second_read = AsyncMock(return_value="account evidence"), AsyncMock(return_value="public evidence")
        gateway = ReadGateway(AsyncMock(return_value=True))
        gateway.register("first", SimpleNamespace(
            claims=lambda url: url == account_url, resolve=lambda url: ReadReference("video", "one", url),
            read_capability=lambda _: ReadCapability.ACCOUNT, read_target=account_read,
        ), capabilities={ReadCapability.ACCOUNT, ReadCapability.PUBLIC})
        gateway.register("second", SimpleNamespace(
            claims=lambda url: url == second_url, resolve=lambda url: ReadReference("post", "two", url),
            read_capability=lambda _: ReadCapability.PUBLIC, read_target=second_read,
        ))
        route = gateway.route(account_url)
        self.assertEqual(route.capability, ReadCapability.ACCOUNT)
        with self.assertRaises(LookupError):
            await gateway.read(ReadRequest("first", "room", account_url, ReadCapability.PUBLIC))
        gateway.set_enabled("first", False)
        self.assertFalse(gateway.route(account_url).available)
        with self.assertRaises(LookupError):
            await gateway.read(ReadRequest("first", "room", account_url, ReadCapability.ACCOUNT))
        account_read.assert_not_awaited()
        self.assertEqual(await gateway.read(ReadRequest("second", "room", second_url)), "public evidence")

    async def test_unauthorized_read_never_calls_provider(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from fat_fish.external_platform.gateway import ReadGateway, ReadRequest

        read = AsyncMock()
        gateway = ReadGateway(AsyncMock(return_value=False))
        gateway.register("fixture", SimpleNamespace(read_target=read))
        with self.assertRaises(PermissionError):
            await gateway.read(ReadRequest("fixture", "room", "target"))
        read.assert_not_called()



class InteractionPolicyTests(unittest.TestCase):
    def test_only_owner_may_enable_and_disabling_revokes_previous_revision(self):
        from fat_fish.external_platform.policy import InteractionPolicy

        owner = Admission(authenticated=True, owner=True)
        friend = Admission(authenticated=True, verified_mutual=True)
        policy = InteractionPolicy()
        checks = dict(capability_allowed=True, privacy_checked=True, rate_allowed=True)
        with self.assertRaises(PermissionError):
            policy.change(friend, True)
        enabled = policy.change(owner, True)
        self.assertFalse(enabled.allows(revision=policy.revision, **checks))
        self.assertTrue(enabled.allows(revision=enabled.revision, **checks))
        self.assertFalse(enabled.change(owner, False).allows(revision=enabled.revision, **checks))



class InteractionSettingsTests(unittest.TestCase):
    def test_persisted_gate_is_idempotent_and_revokes_previous_revision(self):
        import tempfile
        from pathlib import Path
        from fat_fish.external_platform.interaction_settings import InteractionSettings

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "policy.db"
            owner = Admission(authenticated=True, owner=True)
            settings = InteractionSettings(path)
            self.assertFalse(settings.apply(owner).enabled)
            with self.assertRaises(PermissionError):
                settings.apply(Admission(authenticated=True, verified_mutual=True), True)
            first = settings.apply(owner, True)
            reopened = InteractionSettings(path)
            self.assertEqual(reopened.apply(owner, True), first)
            self.assertEqual(reopened.apply(owner, False).revision, first.revision + 1)



class DailyPolicyCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_private_policy_command_persists_and_clears_grant(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from fat_fish.commands.registry import Command, is_lookup
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway

        self.assertTrue(is_lookup(Command("bili", ("policy",))))
        self.assertFalse(is_lookup(Command("bili", ("policy", "off"))))
        with tempfile.TemporaryDirectory() as root:
            gateway = object.__new__(PlatformGateway)
            gateway.path = Path(root) / "ffa.db"
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            other = SimpleNamespace(role=None, principal_id="other")
            message = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
            runtime = SimpleNamespace(authorize=lambda _: owner)
            expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
            command = ["/bili", "policy", "on", "UTC", expiry, "summary"]
            denied = await gateway._bili_command(runtime, message, other, command, object())
            self.assertIn("主人", denied)
            self.assertFalse(gateway.path.with_name("ffa-external-operations.db").exists())
            reply = await gateway._bili_command(runtime, message, owner, command, object())
            self.assertIn("每日额度 1", reply)
            status = ["/bili", "policy"]
            self.assertIn("范围 summary", await gateway._bili_command(runtime, message, owner, status, object()))
            runtime.authorize = lambda _: other
            with self.assertRaises(PermissionError):
                await gateway._bili_command(runtime, message, owner, status + ["off"], object())
            runtime.authorize = lambda _: owner
            self.assertIn("已关闭", await gateway._bili_command(runtime, message, owner, status + ["off"], object()))
            self.assertIn("关闭", await gateway._bili_command(runtime, message, owner, status, object()))

    async def test_publication_requires_acknowledged_preview_and_exact_revision(self):
        from os import environ
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.gateway.platform_gateway import PlatformGateway

        with tempfile.TemporaryDirectory() as root:
            gateway = PlatformGateway(private=Path(root))
            gateway._send_command_receipt = AsyncMock(return_value="unknown")
            now = [0]
            gateway.pending.clock = lambda: now[0]
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            provider = ProviderId("qq", "fixture")
            actor = Account(provider, "actor")
            room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
            runtime = SimpleNamespace(authorize=lambda _: owner)

            async def command(text, event_id, sender=actor):
                msg = SimpleNamespace(text=text, event_id=event_id, media=(), conversation=room, sender=sender)
                event = SimpleNamespace(get_extra=lambda *args: None)
                method = gateway._role_command if text in {"/confirm", "/cancel"} else gateway._bili_command
                return await method(runtime, msg, owner, text.split(), event)

            result = await command("/bili publish draft 第一行\n第二行", "draft-1")
            self.assertIn("未确认完整预览送达", result)
            preview = gateway._send_command_receipt.await_args.args[2]
            self.assertIn("第一行\n第二行", preview)
            self.assertIn("/confirm", preview)
            self.assertNotIn("draft-1", preview)
            self.assertIn("尚未完成", await command("/confirm", "approval-1"))

            async def owner_revoked_at_delivery(event, command, text, *, management, authorized):
                runtime.authorize = lambda _: None
                self.assertFalse(await authorized())
                return "not_submitted"

            gateway._send_command_receipt.side_effect = owner_revoked_at_delivery
            self.assertIn("未确认完整预览送达", await command("/bili publish preview draft-1", "revoked"))
            runtime.authorize = lambda _: owner
            gateway._send_command_receipt.side_effect = None
            self.assertIn("尚未完成", await command("/confirm", "approval-after-revocation"))
            gateway._send_command_receipt.return_value = "submitted"
            self.assertIsNone(await command("/bili publish preview draft-1", "preview-1"))
            self.assertIsNone(await command("/bili publish edit draft-1 1 新版正文", "edit-1"))
            revised = gateway._send_command_receipt.await_args.args[2]
            self.assertIn("新版正文", revised)
            self.assertNotIn("draft-1", revised)
            self.assertIn("没有待确认", await command("/confirm", "different-sender", Account(provider, "other")))
            now[0] = 90
            self.assertIn("已过期", await command("/confirm", "expired"))
            self.assertIsNone(await command("/bili publish draft 最终预览", "draft-2"))
            dispatch = AsyncMock(return_value="unknown")
            receipt = AsyncMock(return_value="succeeded")
            gateway._bili_text_publication = lambda ledger, for_send, owner: SimpleNamespace(
                dispatch_manual=dispatch, reconcile=receipt)
            self.assertIn("不会重发", await command("/confirm", "confirm-1"))
            self.assertIn("已过期", await command("/confirm", "duplicate"))
            dispatch.assert_awaited_once()
            reconcile = "/bili publish reconcile"
            self.assertIn("尚无与当前动态版本匹配", await command(reconcile, "reconcile-1"))
            args = dispatch.await_args.args
            self.assertEqual(args[:3], ("owner", "draft-2", 1))
            actual = PublicationStore(gateway.path.with_name("ffa-external-operations.db"))
            self.assertIsNotNone(actual.claim(*args, authorize=lambda: True))
            self.assertTrue(actual.remember_submission(*args, native_id="111", account="42",
                                                       submitted_at=actual.clock()))
            self.assertTrue(actual.settle(*args, succeeded=True, evidence="fixture verified receipt"))
            with patch.dict(environ, {"FFA_BILI_BOT_UID": "42"}):
                result = await command(reconcile, "reconcile-confirmed")
            self.assertIn("https://www.bilibili.com/opus/111", result)



    async def test_publication_file_preview_routes_to_current_private_owner_and_records_hash(self):
        from contextlib import closing
        import hashlib
        from pathlib import Path
        import sqlite3
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, ProviderId
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway

        with tempfile.TemporaryDirectory() as root:
            gateway = PlatformGateway(private=Path(root))
            gateway._send_command_receipt = AsyncMock(return_value="submitted")
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            provider = ProviderId("lark", "fixture")
            room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
            actor = Account(provider, "actor")
            document = {}
            delivered = []

            def render(directory, text, format, *, editable=None):
                document["text"] = text
                path = Path(directory) / ("sample." + format)
                path.write_bytes(text.encode("utf-8"))
                return path

            async def deliver(sender, target, outgoing, token, *, recheck):
                self.assertEqual((sender, target), (actor, room))
                self.assertTrue(recheck())
                self.assertEqual(token, "bili-preview:" + ("file-preview" if not delivered else "retry-preview"))
                path = Path(outgoing.media[0].reference)
                self.assertEqual(outgoing.media[0].kind, "file")
                self.assertEqual(path.read_text(encoding="utf-8"), document["text"])
                delivered.append(path)
                return len(delivered) > 1

            runtime = SimpleNamespace(
                authorize=lambda _: owner, send=deliver,
                connections={provider: SimpleNamespace(provider=SimpleNamespace(capabilities={Capability.FILE}))},
            )

            async def command(text, event_id):
                message = SimpleNamespace(text=text, event_id=event_id, media=(), conversation=room, sender=actor)
                event = SimpleNamespace(get_extra=lambda *args: None)
                method = gateway._role_command if text == "/confirm" else gateway._bili_command
                return await method(runtime, message, owner, text.split(), event)

            with patch("fat_fish.external_platform.publication_preview.render_publication_preview", side_effect=render):
                self.assertIn("未确认完整预览送达", await command("/bili publish draft 中文\n第二行", "file-preview"))
                self.assertIn("/confirm", document["text"])
                self.assertIn("尚未完成", await command("/confirm", "denied"))
                self.assertIsNone(await command("/bili publish preview file-preview word", "retry-preview"))
                self.assertIn("中文\n第二行", document["text"])
                self.assertIn("尚未启用", await command("/confirm", "approved"))
            gateway._send_command_receipt.assert_not_awaited()
            self.assertTrue(all(not path.exists() for path in delivered))
            with closing(sqlite3.connect(gateway.path.with_name("ffa-external-operations.db"))) as db:
                self.assertEqual(db.execute("SELECT format, sha256 FROM publication_preview").fetchone(),
                                 ("word", hashlib.sha256(document["text"].encode()).hexdigest()))


    async def test_comment_command_requires_owner_and_a_completed_comment_sample(self):
        from pathlib import Path
        from os import environ
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway

        with tempfile.TemporaryDirectory() as root, patch.dict(environ, {"FFA_BILI_BOT_UID": "42"}):
            gateway = PlatformGateway(private=Path(root))
            now = [0]
            gateway.pending.clock = lambda: now[0]
            gateway.memory_bridge = SimpleNamespace(options=lambda: {"content_cards": False})
            gateway._send_command_receipt = AsyncMock(return_value="unknown")
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            other = SimpleNamespace(role=None, principal_id="other")
            runtime = SimpleNamespace(authorize=lambda _: owner)
            address = ProviderId("qq", "fixture")
            sender = Account(address, "owner")
            room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "owner")
            sample = {"state": "succeeded", "result": {
                "source": {"kind": "dynamic", "url": "https://www.bilibili.com/opus/1234"},
                "comments": {"status": "sampled", "comment_target": {"oid": "88", "type": 11}, "items": [{"id": "77"}]},
            }}
            gateway._start_external_reads = lambda: SimpleNamespace(status=lambda *_: sample)

            async def command(text, event_id, admission=owner, *, source=sender, captured=None):
                msg = SimpleNamespace(text=text, event_id=event_id, media=(), conversation=room, sender=source)
                event = SimpleNamespace(get_extra=lambda name: {
                    "_ffa_confirmation_captured": captured is not None,
                    "_ffa_confirmation_at_arrival": captured,
                }.get(name))
                handler = gateway._role_command if text in {"/confirm", "/cancel"} else gateway._bili_command
                return await handler(runtime, msg, admission, text.split(), event)

            text = "/bili comment reply sample 77 原文\n第二行"
            self.assertIn("主人", await command(text, "denied", admission=other))
            self.assertIn("禁用", await command(text, "off"))
            await command("/bili interact full", "enable")
            self.assertIn("必须来自", await command(text.replace("77", "76"), "unverified"))
            self.assertIn("预览送达未确认", await command(text, "draft"))
            preview = gateway._send_command_receipt.await_args.args[2]
            self.assertIn("目标评论 77", preview)
            self.assertIn("原文\n第二行", preview)
            self.assertIn("90 秒内发送 /confirm", preview)
            self.assertNotIn("comment approve", preview)
            self.assertIn("尚未完成", await command("/confirm", "unpreviewed"))
            self.assertIn("直接发送 /confirm", await command("/bili comment send draft 1 invalid", "direct"))
            gateway._send_command_receipt.return_value = "submitted"
            self.assertIsNone(await command("/bili comment preview draft", "preview"))
            captured = gateway.pending.peek(("owner", sender.storage_key), room.storage_key)
            self.assertIsNone(await command("/bili comment edit 更新正文", "edit"))
            self.assertIn("已变化", await command("/confirm", "stale", captured=captured))
            revised = gateway._send_command_receipt.await_args.args[2]
            self.assertIn("更新正文", revised)
            self.assertNotIn("draft 2", revised)
            other_account = Account(address, "other")
            self.assertIn("没有待确认", await command("/confirm", "other-account", source=other_account))
            now[0] = 90
            self.assertIn("已过期", await command("/confirm", "late"))
            self.assertIsNone(await command(text, "cancel-draft"))
            self.assertIn("已取消", await command("/cancel", "cancel"))
            self.assertIn("已过期", await command("/confirm", "cancelled"))

            self.assertIsNone(await command(text, "final-draft"))
            with patch.dict(environ, {"FFA_BILI_ENABLE_COMMENT_PUBLICATION": "0"}):
                self.assertIn("尚未开启", await command("/confirm", "disabled"))
            sample["result"] = {
                "purpose": "reply_candidates", "status": "sampled",
                "source": {"kind": "dynamic", "url": "https://www.bilibili.com/opus/1234"},
                "comment_target": {"oid": "88", "type": 11},
                "items": [{"comment_id": "77", "thread_root": "72", "trigger": "direct_reply"}],
            }
            self.assertIn("只能用于", await command("/bili comment draft sample 内容", "wrong-action"))
            self.assertIsNone(await command(text, "candidate-draft"))
            preview = gateway._send_command_receipt.await_args.args[2]
            self.assertIn("回复根评论 72 · 目标评论 77", preview)
            tool = Path(root) / "bili.mjs"
            tool.touch()
            async def claim(owner_id, operation, version, digest, *, authorize, receipt_scope):
                from fat_fish.external_platform.publication import PublicationStore

                store = PublicationStore(gateway.path.with_name("ffa-external-operations.db"))
                payload = store.claim(owner_id, operation, version, digest, authorize=authorize,
                                      receipt_scope=receipt_scope)
                return "unknown" if payload is not None else "not_claimed"

            dispatch = AsyncMock(side_effect=claim)
            reconcile = AsyncMock(return_value="unknown")
            with patch.dict(environ, {"FFA_BILI_ENABLE_COMMENT_PUBLICATION": "1", "FFA_BILI_WHALE_CLI": str(tool)}), patch(
                "fat_fish.external_platform.bili_comment_post.WhaleCommentPublisher"
            ), patch(
                "fat_fish.external_platform.comment_publication.CommentPublication.dispatch", dispatch
            ), patch(
                "fat_fish.external_platform.comment_publication.CommentPublication.reconcile", reconcile
            ):
                self.assertIn("待对账", await command("/confirm", "confirmed"))
                self.assertIn("已过期", await command("/confirm", "replay"))
                dispatch.assert_awaited_once()
                first = dispatch.await_args.args
                self.assertEqual(first[:3], ("owner", "candidate-draft", 1))
                self.assertIsNone(await command(text, "new-same-content"))
                self.assertIn("当前没有可执行", await command("/confirm", "duplicate-content"))
                gateway = PlatformGateway(private=Path(root))
                self.assertIn("没有已提交", await command("/bili comment reconcile", "check-other",
                                                             source=other_account))
                legacy_reconcile = "/bili comment reconcile " + " ".join(map(str, first[1:]))
                self.assertIn("没有这项", await command(legacy_reconcile, "check-other-explicit",
                                                       source=other_account))
                self.assertIn("待对账", await command("/bili comment reconcile", "check"))
                reconcile.assert_awaited_once()
                self.assertEqual(reconcile.await_args.args, first)


class FavoriteCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_add_requires_owner_and_interaction_then_passes_the_verified_target(self):
        from pathlib import Path
        from os import environ
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway

        url = "https://www.bilibili.com/video/BV1FAke00000"
        with tempfile.TemporaryDirectory() as root:
            gateway = object.__new__(PlatformGateway)
            gateway.path = Path(root) / "ffa.db"
            tool = Path(root) / "bili.mjs"
            tool.touch()
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            denied = SimpleNamespace(role=None, principal_id="other")
            runtime = SimpleNamespace(authorize=lambda _: owner)
            room = SimpleNamespace(kind=ChatKind.PRIVATE, storage_key="room")
            sender = SimpleNamespace(subject="owner")
            target = SimpleNamespace(oid="88", comment_type=1, target=url)
            gateway._start_external_reads = lambda: SimpleNamespace(verified_reply_target=lambda *_: target)

            async def command(text, admission=owner):
                message = SimpleNamespace(text=text, event_id=text, media=(), conversation=room, sender=sender)
                return await gateway._bili_command(runtime, message, admission, text.split(), object())

            mock = AsyncMock(return_value={"status": "already_present"})
            env = {"FFA_BILI_WHALE_CLI": str(tool), "FFA_BILI_WHALE_PROFILE_DIR": root,
                   "FFA_BILI_BOT_UID": "42", "FFA_BILI_FAVORITE_FOLDER_ID": "74", "FFA_BILI_ENABLE_FAVORITE_PUBLICATION": "1"}
            with patch.dict(environ, env), patch(
                "fat_fish.external_platform.video_interaction_publication.VideoInteractionPublication.add", mock
            ):
                text = "/bili favorite add parent 这个视频值得复看"
                self.assertIn("主人", await command(text, denied))
                self.assertIn("互动总闸", await command(text))
                mock.assert_not_awaited()
                await command("/bili interact on")
                self.assertIn("已有此视频", await command(text))
                args = mock.await_args.args
                self.assertEqual((args[2].target, args[2].aid, args[2].folder, args[2].reason),
                                 (url, "88", "74", "这个视频值得复看"))
                self.assertIn("没有待对账", await command("/bili favorite pending"))
                self.assertIn("实例能力", await command("/bili like add parent"))
                with patch.dict(environ, {"FFA_BILI_ENABLE_LIKE_PUBLICATION": "1"}):
                    self.assertIn("近期点赞", await command("/bili like add parent"))
                    self.assertEqual(mock.await_args.args[2].target, url)
                    self.assertEqual(mock.await_args.args[2].aid, "88")
                    self.assertFalse(hasattr(mock.await_args.args[2], "folder"))
                    from fat_fish.external_platform.video_interaction_publication import DynamicLikeIntent
                    dynamic = DynamicLikeIntent("https://www.bilibili.com/opus/5656", "5656")
                    gateway._start_external_reads = lambda: SimpleNamespace(verified_public_dynamic_target=lambda *_: dynamic)
                    self.assertIn("动态的点赞", await command("/bili like-dynamic add parent"))
                    self.assertEqual(mock.await_args.args[2], dynamic)


class BiliExternalMediaCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_upload_consent_is_required_for_owner_queue(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway

        for command, method in (("transcribe", "submit_audio_transcription"), ("vision", "submit_video_vision")):
            gateway = object.__new__(PlatformGateway)
            submit = Mock(return_value="fixture-task")
            gateway._start_external_reads = lambda: SimpleNamespace(
                **{method: submit}, scheduler=SimpleNamespace(notify=Mock()),
            )
            runtime = SimpleNamespace()
            message = SimpleNamespace(media=(), conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            self.assertIn("allow-upload", await gateway._bili_command(
                runtime, message, owner, f"/bili {command} fixture".split(), object(),
            ))
            submit.assert_not_called()
            self.assertIn("fixture-task", await gateway._bili_command(
                runtime, message, owner, f"/bili {command} fixture allow-upload".split(), object(),
            ))
            submit.assert_called_once_with(message, "owner", "fixture")


class BiliAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_refreshes_mutual_status_without_granting_dm_or_binding(self):
        from os import environ
        from pathlib import Path
        from subprocess import TimeoutExpired
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.gateway.platform_gateway import PlatformGateway

        with tempfile.TemporaryDirectory() as root:
            gateway = PlatformGateway(private=Path(root))
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            runtime = SimpleNamespace(authorize=lambda _: owner)
            message = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
            cli = Path(root) / "bili.mjs"
            cli.touch()
            args = ["/bili", "access", "51", "refresh"]
            local = {"FFA_BILI_BOT_UID": "42", "FFA_BILI_WHALE_CLI": str(cli),
                     "FFA_BILI_WHALE_PROFILE_DIR": root}
            with patch.dict(environ, local), patch(
                "fat_fish.external_platform.bili_poller.WhalePrivateReader._request",
                return_value={"bot_follows": True, "peer_follows": False},
            ) as observe:
                first = await gateway._bili_command(runtime, message, owner, args, object())
                self.assertIn("业务读取 关闭", first)
                observe.return_value["peer_follows"] = True
                refreshed = await gateway._bili_command(runtime, message, owner, args, object())
                self.assertIn("已验证互关", refreshed)
                self.assertIn("业务读取 允许", refreshed)
                self.assertIn("私信会话 未授权", refreshed)

                def revoke_during_read(*_):
                    runtime.authorize = lambda _: None
                    return {"bot_follows": True, "peer_follows": True}

                observe.side_effect = revoke_during_read
                rejected = await gateway._bili_command(
                    runtime, message, owner, ["/bili", "access", "52", "refresh"], object())
                self.assertIn("未取得", rejected)
                access = BiliAccessStore(gateway.path.with_name("ffa-external-policy.db"), "42")
                self.assertEqual(access.revision("52"), 0)

            runtime.authorize = lambda _: owner
            with patch.dict(environ, local), patch(
                "fat_fish.integrations.bilibili_read._run_read_process", side_effect=TimeoutExpired("fixture", 10)
            ):
                late = await gateway._bili_command(runtime, message, owner, args, object())
                self.assertIn("未取得", late)
                self.assertEqual(access.revision("51"), 2)

    async def test_persisted_relation_is_separate_from_dm_and_revocation_fences_results(self):
        from pathlib import Path
        import tempfile
        from fat_fish.external_platform.bili_access import BiliAccessStore

        now = [10]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "policy.db"
            store = BiliAccessStore(path, "42", clock=lambda: now[0])
            self.assertTrue(store.observe_relationship("51", authenticated_bot="42", bot_follows=True,
                                                       peer_follows=False, revision=0))
            self.assertEqual(store.resolve("51", authenticated=True, reachable=True)["role"], "visitor")
            previous = store.revision("51")
            self.assertTrue(store.observe_relationship("51", authenticated_bot="42", bot_follows=True,
                                                       peer_follows=True, revision=previous))
            state = store.resolve("51", authenticated=True, reachable=True)
            self.assertEqual(state["role"], "admitted")
            self.assertFalse(state["may_contact"])
            self.assertFalse(store.observe_relationship("51", authenticated_bot="42", bot_follows=False,
                                                       peer_follows=False, revision=previous))
            now[0] += 121
            self.assertEqual(store.resolve("51", authenticated=True)["role"], "visitor")
            store.change("51", "grant-dm", authorize_owner=lambda: True)
            reopened = BiliAccessStore(path, "42", clock=lambda: now[0])
            self.assertFalse(reopened.resolve("51", authenticated=True)["may_read"])
            self.assertTrue(reopened.resolve("51", authenticated=True, reachable=True)["may_contact"])
            old = reopened.revision("51")
            reopened.change("51", "revoke", authorize_owner=lambda: True)
            self.assertFalse(reopened.observe_relationship("51", authenticated_bot="42", bot_follows=True,
                                                          peer_follows=True, revision=old))
            self.assertFalse(reopened.resolve("51", authenticated=True, reachable=True)["may_contact"])
            self.assertEqual(BiliAccessStore(path, "43").resolve("51", authenticated=True)["role"], "visitor")


class ExternalInterestCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_separate_bot_and_user_topics_and_revokes_only_one_purpose(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.persona.chat_settings import ChatSettings

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            gateway = object.__new__(PlatformGateway)
            settings = gateway.chat_settings = ChatSettings(Path(folder) / "chat.json")
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            message = SimpleNamespace(event_id="source-event", conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
            runtime = SimpleNamespace(authorize=lambda _: owner)

            async def run(text):
                return await gateway._bili_command(runtime, message, owner, text.split(), object())

            await run("/bili interest mine add 火车")
            await run("/bili interest bot add 历史")
            self.assertEqual(settings.external_interest_topics("user", "owner", purpose="recommendation"), ())
            await run("/bili interest mine on")
            await run("/bili interest bot on")
            self.assertEqual(settings.external_interest_topics("user", "owner", purpose="recommendation"), ("火车",))
            self.assertEqual(settings.external_interest_topics("bot", "42", purpose="exploration"), ("历史",))
            with self.assertRaises(PermissionError):
                settings.external_interest_topics("user", "owner", purpose="exploration")
            self.assertEqual(settings.external_interest_topics("bot", "43", purpose="exploration"), ("历史",))
            await run("/bili interest mine off")
            self.assertEqual(settings.external_interest_topics("user", "owner", purpose="recommendation"), ())
            self.assertEqual(settings.external_interest_topics("bot", "42", purpose="exploration"), ("历史",))
            settings.erase_principal("owner")
            self.assertNotIn("owner", settings.read()["external_interests"]["user"])
            self.assertIn("assistant", settings.read()["external_interests"]["bot"])


class RecommendationCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_personal_recommendation_requires_separate_owner_grant(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.persona.chat_settings import ChatSettings

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            root = Path(folder)
            gateway = object.__new__(PlatformGateway)
            gateway.path = root / "instance"
            gateway.chat_settings = ChatSettings(root / "chat.json")
            gateway._share_bili_account = lambda *_: SimpleNamespace(subject="51")
            access = BiliAccessStore(root / "ffa-external-policy.db", "42")
            member = SimpleNamespace(role=CoreRole.MEMBER, principal_id="member")
            runtime = SimpleNamespace(authorize=lambda _: member)
            message = SimpleNamespace(event_id="fixture", conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
            event = object()

            async def command(*args):
                return await gateway._bili_command(runtime, message, member, ["/bili", *args], event)

            with self.assertRaises(PermissionError):
                access.change("51", "grant-recommend", authorize_owner=lambda: False)
            access.change("51", "grant-recommend", authorize_owner=lambda: True)
            self.assertEqual(access.resolve("51", authenticated=True)["role"], "visitor")
            access.change("51", "grant-read", authorize_owner=lambda: True)
            self.assertIn("本人推荐兴趣", await command("interest", "mine", "add", "铁路"))
            self.assertIn("本人推荐兴趣", await command("interest", "mine", "on"))
            self.assertIn("请由主人", await command("interest", "bot", "add", "海洋"))
            self.assertIn("请由主人", await command("publish", "draft", "公开发布"))
            self.assertFalse(access.resolve("51", authenticated=True)["dm_granted"])
            access.change("51", "revoke-recommend", authorize_owner=lambda: True)
            self.assertIn("需要当前的推荐授权", await command("interest", "mine", "add", "未获准"))
            self.assertIn("明确推荐授权", await command("recommend"))
            self.assertTrue(access.resolve("51", authenticated=True)["may_read"])
            access.change("51", "grant-recommend", authorize_owner=lambda: True)
            access.change("51", "revoke", authorize_owner=lambda: True)
            access.change("51", "grant-read", authorize_owner=lambda: True)
            self.assertFalse(access.resolve("51", authenticated=True)["recommend_granted"])

    async def test_recommendation_stays_in_current_conversation_and_deduplicates_across_platforms(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.persona.chat_settings import ChatSettings
        from fat_fish.tasks.store import TaskStore

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            root = Path(folder)
            gateway = object.__new__(PlatformGateway)
            settings = gateway.chat_settings = ChatSettings(root / "chat.json")
            settings.configure_external_interest("user", "owner", "add", "私人兴趣", source="explicit",
                                                 authorize=lambda: True)
            settings.configure_external_interest("user", "owner", "on", "", source="explicit",
                                                 authorize=lambda: True)
            settings.configure_external_interest("bot", "42", "add", "Bot 主题", source="explicit",
                                                 authorize=lambda: True)
            owner = SimpleNamespace(role=CoreRole.OWNER, principal_id="owner")
            runtime = SimpleNamespace(authorize=lambda _: owner)
            target = "https://www.bilibili.com/video/BV1FAke00000"
            evidence = SimpleNamespace(memory_id="memory", event_id="reading", revision=1,
                                       card_id="card", card_version=1)
            recommendation = AsyncMock(return_value=((target, "已读内容", evidence),))
            gateway.memory_bridge = SimpleNamespace(recommend_read_experiences=recommendation,
                                                     runtime=SimpleNamespace(evidence_active=AsyncMock(return_value=True)))
            gateway._start_external_reads = lambda: SimpleNamespace(store=TaskStore(root / "external.db"))
            send = gateway._send_command_receipt = AsyncMock(return_value="submitted")
            qq = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE, provider="qq"))
            lark = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE, provider="lark"))
            qq_event, lark_event = object(), object()
            self.assertIsNone(await gateway._bili_command(runtime, qq, owner, ["/bili", "recommend"], qq_event))
            self.assertIn("尚未推荐",
                          await gateway._bili_command(runtime, lark, owner, ["/bili", "recommend"], lark_event))
            send.assert_awaited_once()
            self.assertIs(send.await_args.args[0], qq_event)
            self.assertIn(target, send.await_args.args[2])
            self.assertNotIn("私人兴趣", send.await_args.args[2])
            recommendation.assert_awaited_with("42", ("私人兴趣",), excluded_targets=(target,))


class ShareCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_recipient_only_link_delivery_requires_current_grant_and_source(self):
        from contextlib import ExitStack
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role as CoreRole
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.tasks.store import TaskStore

        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            path = Path(folder)
            gateway = PlatformGateway(private=path)
            runtime = gateway.communication()
            runtime.seen.open()
            stack.callback(runtime.seen.close)
            qq, lark, bili = ProviderId("qq", "q"), ProviderId("lark", "l"), ProviderId("bilibili", "b")
            owner, member, linked = Account(qq, "100"), Account(qq, "200"), Account(lark, "ou_member")
            bili_member = Account(bili, "77")
            runtime.identities.confirm_owner_challenge(owner, runtime.identities.issue_owner_challenge(owner))
            principal = runtime.identities.observe(member)
            runtime.identities.provision(owner, member, CoreRole.MEMBER)
            for account in (linked, bili_member):
                runtime.identities.confirm_platform_link(account, runtime.identities.invite(owner, member, account))
            self.assertEqual(runtime.identities.principal_id(linked), principal)
            source = Conversation(qq, "botq", ChatKind.PRIVATE, member.subject, member.subject)
            target = Conversation(lark, "botl", ChatKind.PRIVATE, linked.subject, linked.subject)
            other = Conversation(lark, "botl", ChatKind.PRIVATE, "ou_owner", "ou_owner")
            attempts = []

            async def send(room, outgoing, allowed):
                self.assertTrue(allowed())
                attempts.append((room, outgoing.text))

            def provider(address, bot, rooms):
                return SimpleNamespace(address=address, bot=bot, capabilities={Capability.TEXT, Capability.PUSH},
                                       start=AsyncMock(), stop=AsyncMock(), healthy=AsyncMock(return_value=True),
                                       observed_private_rooms=lambda account: tuple(room for room in rooms if room.peer == account.subject),
                                       send_checked=AsyncMock(side_effect=send))

            for slot in (provider(qq, "botq", (source,)), provider(lark, "botl", (target, other)),
                         BiliInboxProvider(bili, "42")):
                runtime.register(slot)
                await runtime.enable(slot.address)
            access = BiliAccessStore(path / "ffa-external-policy.db", "42")
            store = TaskStore(path / "ffa-external-reads.db")
            url = "https://www.bilibili.com/video/BV1FAke00000"
            token = store.claim_recommendation(principal, url)
            proof = {"bot": "42", "memory_id": "mem", "event_id": "reading", "card_id": "card",
                     "card_version": 1, "revision": 1}
            store.settle_recommendation(principal, url, token, submitted=True, share_evidence=proof)
            evidence_active = [True]
            gateway.memory_bridge.runtime = SimpleNamespace(evidence_active_now=lambda _: evidence_active[0])
            event = MessageEvent(source, member, "1", 0, f"/bili share {token} lark")
            words = event.text.split()
            admission = runtime.authorize(event)
            self.assertIn("获准身份", await gateway._bili_command(runtime, event, admission, words, object()))
            access.change("77", "grant-read", authorize_owner=lambda: True)
            impostor = MessageEvent(Conversation(qq, "botq", ChatKind.PRIVATE, "100", "100"), owner, "2", 0, event.text)
            self.assertIn("没有发给当前身份", await gateway._bili_command(runtime, impostor,
                                                                        runtime.authorize(impostor), words, object()))
            evidence_active[0] = False
            self.assertIn("来源失效", await gateway._bili_command(runtime, event, admission, words, object()))
            self.assertFalse(attempts)
            evidence_active[0] = True
            shorthand = "/bili share lark".split()
            self.assertIn("没有发给当前身份", await gateway._bili_command(
                runtime, impostor, runtime.authorize(impostor), shorthand, object()))
            self.assertIn("所选渠道投递", await gateway._bili_command(runtime, event, admission, shorthand, object()))
            self.assertEqual(attempts, [(target, url)])
            self.assertIn("原渠道", await gateway._bili_command(runtime, event, admission, words[:3]+["qq"], object()))
            self.assertEqual(attempts, [(target, url)])
            await runtime.stop_all()

    async def test_bili_share_does_not_accept_other_peer_or_retry_after_unknown(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.bili_comment_post import CommentIntent
        from fat_fish.external_platform.policy import Admission
        from fat_fish.external_platform.share import ShareDispatch
        from fat_fish.tasks.store import TaskStore

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 100)
            dispatcher = ShareDispatch(None, store)
            actor = Admission(authenticated=True, explicit_grant=True)
            url = "https://www.bilibili.com/opus/1234"
            token = store.claim_recommendation("principal", url)
            store.settle_recommendation("principal", url, token, submitted=True, share_evidence={})
            offer = store.share_offer(token, "principal")
            intent = CommentIntent(url, "5678", 11, "@接收者 分享链接：" + url)

            async def post(_, check):
                check("42")
                return "7890"

            row = {"oid": "5678", "type": 11, "reply": "7890", "root": "0", "parent": "0",
                   "author": "42", "body": intent.body, "visibility": 0, "created": 100, "mentions": ["100"]}
            receiver = SimpleNamespace(account="42", submit=AsyncMock(side_effect=post),
                                       read_public=AsyncMock(return_value=row))
            args = dict(token=token, principal="principal", actor=actor, intent=intent, peer="77",
                        authorize=lambda: True, publisher=receiver)
            self.assertEqual(await dispatcher.bilibili_mention(**args), "unknown")
            row["mentions"] = ["77"]
            self.assertEqual(await dispatcher.bilibili_mention(**args), "unknown")
            receiver.submit.assert_awaited_once()
            self.assertEqual(await dispatcher.bilibili_dm(token, "principal", actor, offer, "77",
                                                           authorize=lambda: True, publisher=None, reader=None),
                             "already_chosen")


            next_url = "https://www.bilibili.com/opus/1235"
            next_token = store.claim_recommendation("principal", next_url)
            store.settle_recommendation("principal", next_url, next_token, submitted=True, share_evidence={})
            confirmed = CommentIntent(next_url, "5678", 11, "@接收者 分享链接：" + next_url)
            row["body"] = confirmed.body
            self.assertEqual(await dispatcher.bilibili_mention(**{**args, "token": next_token, "intent": confirmed}),
                             "submitted")

            dm_url = "https://www.bilibili.com/opus/1236"
            dm_token = store.claim_recommendation("principal", dm_url)
            store.settle_recommendation("principal", dm_url, dm_token, submitted=True, share_evidence={})

            async def deliver(peer, body, allowed):
                self.assertEqual((peer, body), ("77", dm_url))
                self.assertTrue(await allowed())
                return "56789", 100

            dm = SimpleNamespace(reply=AsyncMock(side_effect=deliver))
            history = SimpleNamespace(verify_reply=AsyncMock(return_value=False))
            dm_offer = store.share_offer(dm_token, "principal")
            self.assertEqual(await dispatcher.bilibili_dm(dm_token, "principal", actor, dm_offer,
                                                           "77", authorize=lambda: True, publisher=dm, reader=history),
                             "unknown")
            history.verify_reply.assert_awaited_once_with("77", "56789", dm_url, 100)
            self.assertEqual(store.latest_share_token("principal", pending_dm=True), dm_token)
            self.assertIsNone(store.latest_share_token("other", pending_dm=True))

            restored = ShareDispatch(None, TaskStore(store.path, clock=lambda: 101))
            history.verify_reply.reset_mock()
            history.verify_reply.return_value = True
            args = dict(token=dm_token, offer=dm_offer, reader=history)
            self.assertEqual(await restored.reconcile_bilibili_dm(**args, peer="77", authorize=lambda: False),
                             "unknown")
            self.assertEqual(await restored.reconcile_bilibili_dm(**args, peer="88", authorize=lambda: True),
                             "already_chosen")
            history.verify_reply.assert_not_awaited()
            self.assertEqual(await restored.reconcile_bilibili_dm(**args, peer="77", authorize=lambda: True),
                             "submitted")
            history.verify_reply.assert_awaited_once_with("77", "56789", dm_url, 100)
            dm.reply.assert_awaited_once()
            self.assertIsNone(store.latest_share_token("principal", pending_dm=True))
            self.assertEqual(restored.store.latest_share_token("principal"), dm_token)
