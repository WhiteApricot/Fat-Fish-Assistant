import tempfile
import unittest
from pathlib import Path

from fat_fish.external_platform.bili_inbox import BiliInbox


class BiliInboxTests(unittest.TestCase):
    def test_page_and_delivery_are_scoped_and_durable(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "dm.db"
            inbox = BiliInbox(path)
            scope = dict(instance="fixture", bot="123", peer="456")
            row = {"sender": "456", "type": 1, "key": "789", "ts": 10, "text": "hello"}
            self.assertTrue(inbox.stage(**scope, expected_cursor=None, next_cursor="x", rows=[row]))
            self.assertFalse(inbox.stage(**scope, expected_cursor=None, next_cursor="ignored", rows=[]))
            reopened = BiliInbox(path)
            event, = reopened.pending(**scope)
            self.assertEqual(event.sender.subject, "456")
            self.assertEqual(reopened.cursor(**scope), "x")
            self.assertEqual(reopened.pending("fixture", "123", "999"), [])
            self.assertTrue(reopened.acknowledge(event))
            self.assertTrue(reopened.stage(**scope, expected_cursor="x", next_cursor="y", rows=[row]))
            self.assertEqual(reopened.pending(**scope), [])

    def test_wrong_sender_does_not_advance_cursor(self):
        with tempfile.TemporaryDirectory() as root:
            inbox = BiliInbox(Path(root) / "dm.db")
            scope = dict(instance="fixture", bot="123", peer="456")
            with self.assertRaises(ValueError):
                inbox.stage(**scope, expected_cursor=None, next_cursor="x",
                            rows=[{"sender": "999", "type": 1, "key": "789", "ts": 10, "text": "hi"}])
            self.assertIsNone(inbox.cursor(**scope))


class BiliIdentityBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_binding_only_polls_the_exact_peer_and_does_not_admit_ordinary_dm(self):
        import hashlib
        import re
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.external_platform.bili_poller import BiliDmService, BiliPrivatePage
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.memory.experience import contains_secret
        from test_communication import ControlledProvider

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {
                "FFA_BILI_BOT_UID": "123", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1"}):
            root = Path(folder)
            gateway = PlatformGateway(private=root)
            runtime = gateway.communication()
            identities = runtime.identities
            qq = ProviderId("qq", "fixture")
            address = ProviderId("bilibili", "fixture")
            source = ControlledProvider(qq)
            source.verification_capabilities = ("account",)
            source.verify_account = AsyncMock(side_effect=lambda event: event.sender)
            runtime.register(source)
            runtime.register(BiliInboxProvider(address, "123"))
            await runtime.enable(qq)
            await runtime.enable(address)
            owner = Account(qq, "100")
            identities.confirm_owner_challenge(owner, identities.issue_owner_challenge(owner))
            room = Conversation(qq, "900", ChatKind.PRIVATE, "100", "native")
            message = MessageEvent(room, owner, "bind", 0, "")
            admission = runtime.authorize(message)
            inbox = BiliInbox(root / "inbox.db")
            access = BiliAccessStore(root / "policy.db", "123")
            proofs = AsyncMock(return_value=())
            ordinary = AsyncMock()
            async def deliver(account, body, allowed):
                self.assertTrue(await allowed())
                return True

            receipt = AsyncMock(side_effect=deliver)
            enabled = True
            fetch = AsyncMock(side_effect=lambda *, bot, peer, cursor: BiliPrivatePage(bot, peer, "initial", ()))
            service = BiliDmService(instance="fixture", access=access, inbox=inbox, fetch_page=fetch,
                                    authorize_scope=AsyncMock(return_value=True), handle=ordinary,
                                    binding_reader=proofs, binding_receipt=receipt,
                                    binding_enabled=lambda: enabled)
            gateway._external_dm = service
            runtime.identity_binding_routes[address.platform] = service

            class CommandEvent:
                def stop_event(self):
                    pass

                plain_result = staticmethod(str)
                send = AsyncMock()

            from dataclasses import replace
            event = CommandEvent()
            command = replace(message, text="/invite bili 456")
            self.assertTrue(await gateway._identity_command(runtime, command, event))
            result = event.send.await_args.args[0]
            token = re.search(r"/link ([A-Za-z0-9_-]{43})", result)[1]
            self.assertTrue(contains_secret(result))
            self.assertIn("180 秒", result)
            target = Account(address, "456")
            self.assertIsNone(identities.principal_id(target))
            with self.assertRaises(PermissionError):
                identities.confirm_platform_link(target, token)
            with self.assertRaises(PermissionError):
                identities.confirm_scoped_invitation(Account(address, "999"), hashlib.sha256(token.encode()).hexdigest(),
                                                      service.binding_context, identities.clock(), authorize=lambda: True)
            digest = hashlib.sha256(token.encode()).hexdigest()
            proofs.return_value = ({"digest": digest, "ts": int(identities.clock()) - 10},)
            await service.poll_once(runtime)
            self.assertIsNone(identities.principal_id(target))

            async def revoke(**_):
                nonlocal enabled
                enabled = False
                return ({"digest": digest, "ts": int(identities.clock())},)

            proofs.side_effect = revoke
            await service.poll_once(runtime)
            self.assertIsNone(identities.principal_id(target))
            enabled = True
            proofs.side_effect = None
            proofs.return_value = ({"digest": digest, "ts": int(identities.clock())},)
            # Binding commits, then the original process exits before it claims the receipt.
            with patch.object(runtime, "send_binding_receipts", AsyncMock()):
                await service.poll_once(runtime)
            self.assertEqual(identities.principal_id(target), identities.principal_id(owner))
            self.assertFalse(identities.scoped_invitation_peers(service.binding_context))
            receipt.assert_not_awaited()
            from fat_fish.core.identity import IdentityDirectory
            reopened = IdentityDirectory(identities.path)
            self.assertEqual(reopened.pending_binding_receipts(service.binding_context),
                             [(digest, target.storage_key)])
            await service.poll_once(runtime)
            self.assertFalse(reopened.pending_binding_receipts(service.binding_context))
            self.assertEqual(proofs.await_count, 3)
            proofs.assert_awaited_with(bot="123", peer="456")
            receipt.assert_awaited_once()
            account, body, allowed = receipt.await_args.args
            self.assertEqual((account, body), (target, "【系统】账号验证已完成。"))
            self.assertEqual(runtime.seen.delivery("identity-binding-receipt", digest), "completed")
            self.assertFalse(await allowed())
            ordinary.assert_not_awaited()
            fetch.assert_awaited_once_with(bot="123", peer="456", cursor=None)
            self.assertEqual(inbox.cursor("fixture", "123", "456"), "initial")
            self.assertFalse(access.resolve("456", authenticated=True)["dm_granted"])
            self.assertIn("已验证", await gateway._platform_invite(runtime, message, admission, "bili", "456", "status"))
            self.assertIn("/unlink bili", await gateway._platform_invite(runtime, message, admission, "bili", "457"))
            identities.unlink(owner, target)
            self.assertIn("绑定验证码", await gateway._platform_invite(runtime, message, admission, "bili", "457"))
            self.assertIn("已取消", await gateway._platform_invite(runtime, message, admission, "bili", "457", "cancel"))
            self.assertFalse(identities.scoped_invitation_peers(service.binding_context))
            access.change("458", "grant-read", authorize_owner=lambda: True)
            self.assertIn("绑定验证码", await gateway._platform_invite(runtime, message, admission, "bili", "458"))
            await gateway._platform_invite(runtime, message, admission, "bili", "458", "cancel")
            enabled = False
            self.assertFalse(await allowed())

            enabled = True
            observed = Account(address, "459")
            previous = identities.observe(observed)
            legacy = await gateway._platform_invite(runtime, message, admission, "bili", "459")
            self.assertEqual(identities.principal_id(observed), previous)
            self.assertFalse(identities.pending_principal_cleanup())
            second_token = re.search(r"/link ([A-Za-z0-9_-]{43})", legacy)[1]
            second_digest = hashlib.sha256(second_token.encode()).hexdigest()
            proofs.return_value = ({"digest": second_digest, "ts": int(identities.clock())},)
            receipt.side_effect = None
            receipt.return_value = False
            await service.poll_once(runtime)
            await service.poll_once(runtime)
            self.assertEqual(identities.principal_id(observed), identities.principal_id(owner))
            self.assertEqual(identities.pending_principal_cleanup(), ((previous, 15),))
            self.assertEqual(runtime.seen.delivery("identity-binding-receipt", second_digest), "unknown")
            self.assertEqual(receipt.await_count, 2)

            # A crash after claim leaves transmission uncertain and must not resend.
            identities.unlink(owner, Account(address, "459"))
            legacy = await gateway._platform_invite(runtime, message, admission, "bili", "460")
            last_token = re.search(r"/link ([A-Za-z0-9_-]{43})", legacy)[1]
            last_digest = hashlib.sha256(last_token.encode()).hexdigest()
            proofs.return_value = ({"digest": last_digest, "ts": int(identities.clock())},)
            with patch.object(runtime, "send_binding_receipts", AsyncMock()):
                await service.poll_once(runtime)
            runtime.seen.begin_delivery("identity-binding-receipt", last_digest)
            await service.poll_once(runtime)
            self.assertEqual(runtime.seen.delivery("identity-binding-receipt", last_digest), "unknown")
            self.assertFalse(reopened.pending_binding_receipts(service.binding_context))
            self.assertEqual(receipt.await_count, 2)

            identities.unlink(owner, Account(address, "460"))
            issue_time = 5000
            identities.clock = lambda: issue_time
            pending = await gateway._platform_invite(runtime, message, admission, "bili", "461")
            self.assertIn("180 秒", pending)
            before = proofs.await_count
            issue_time += 180
            await service.poll_bindings(runtime)
            self.assertEqual(proofs.await_count, before)
            self.assertIsNone(identities.principal_id(Account(address, "461")))


class BiliPollerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_binding_is_used_for_recurring_dm_polls(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fat_fish.core.identity import Role
        from fat_fish.external_platform.bili_poller import BiliDmService

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            from fat_fish.external_platform.bili_access import BiliAccessStore
            access = BiliAccessStore(path / "policy.db", "789")
            inbox = BiliInbox(path / "inbox.db")
            access.change("999", "grant-dm", authorize_owner=lambda: True)
            identities = SimpleNamespace(
                verified_chat_bindings=lambda provider, *, minimum_role: (
                    {"123": "owner-link"} if minimum_role == Role.OWNER else
                    {"123": "owner-link", "456": "member-link"}
                ),
            )
            runtime = SimpleNamespace(identities=identities)
            service = BiliDmService(instance="fixture", access=access, inbox=inbox, fetch_page=None,
                                    authorize_scope=None, handle=None, binding_reader=AsyncMock())
            service._poll_peer = AsyncMock()
            service.poll_bindings = AsyncMock()
            await service.poll_once(runtime)
            service._poll_peer.assert_awaited_once_with(runtime, "123", 1)
            self.assertEqual(service.owner_poll_interval, 300)
            self.assertEqual(service.interval, 15)
            self.assertEqual(service.binding_timeout, 180)
            self.assertIsNone(service.live_dm(runtime, "456"))
            self.assertIsNone(service.live_dm(runtime, "999"))
            service.poll_bindings.assert_awaited_once_with(runtime)

    async def test_baseline_then_withdrawal_and_late_page(self):
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.bili_poller import BiliPrivatePage, BiliPrivatePoller

        with tempfile.TemporaryDirectory() as root:
            inbox = BiliInbox(Path(root) / "dm.db")
            scope = dict(instance="fixture", bot="123", peer="456")
            old = dict(sender="456", type=1, key="old", ts=1, text="historic")
            new = dict(sender="456", type=1, key="new", ts=2, text="fresh")
            fetch = AsyncMock(side_effect=[
                BiliPrivatePage("123", "456", "base", (old,)),
                BiliPrivatePage("123", "456", "next", (new,)),
                BiliPrivatePage("123", "456", "removed", (new,), ("new",)),
                BiliPrivatePage("123", "456", "replay", (new,)),
            ])
            poller = BiliPrivatePoller(inbox, fetch_page=fetch, authorize=AsyncMock(return_value=True))
            self.assertTrue(await poller.poll(**scope))
            self.assertEqual(inbox.pending(**scope), [])
            self.assertTrue(await poller.poll(**scope))
            self.assertEqual([e.message_id for e in inbox.pending(**scope)], ["new"])
            self.assertTrue(await poller.poll(**scope))
            self.assertTrue(await poller.poll(**scope))
            self.assertEqual(inbox.pending(**scope), [])

    async def test_revocation_after_fetch_keeps_cursor(self):
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.bili_poller import BiliPrivatePage, BiliPrivatePoller

        with tempfile.TemporaryDirectory() as root:
            inbox = BiliInbox(Path(root) / "dm.db")
            scope = dict(instance="fixture", bot="123", peer="456")
            poller = BiliPrivatePoller(inbox, authorize=AsyncMock(side_effect=[True, False]),
                                       fetch_page=AsyncMock(return_value=BiliPrivatePage("123", "456", "cursor", ())))
            with self.assertRaises(PermissionError):
                await poller.poll(**scope)
            self.assertIsNone(inbox.cursor(**scope))



class WhalePrivateReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_history_adapter_runs_with_offline_upstream_fixture(self):
        import hashlib
        import shutil
        if not shutil.which("node"):
            self.skipTest("Node.js is required for the fixed-tool bridge fixture")
        from fat_fish.external_platform.bili_poller import WhalePrivateReader

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "tools"
            (tools / "lib").mkdir(parents=True)
            profile = root / "profile"
            (profile / ".bili-ai").mkdir(parents=True)
            (profile / ".bili-ai/credentials.json").write_text("{}", encoding="utf-8")
            (tools / "lib/cred.mjs").write_text(
                "export const loadCred = () => ({sessdata:'synthetic-not-a-cookie',bili_jct:'0'.repeat(32)});"
                "export const looksLikeJct = () => true;", encoding="utf-8")
            (tools / "lib/json-exact.mjs").write_text(
                "export const exactJson = reply => reply.json();", encoding="utf-8")
            (tools / "lib/msgfeed.mjs").write_text("export const makeHeaders = () => ({});", encoding="utf-8")
            (tools / "lib/traffic.mjs").write_text(
                "export const guardedFetch = async (url, options) => {"
                "if (!url.endsWith('/x/web-interface/nav') || options.redirect !== 'error') throw Error();"
                "return Response.json({code:0,data:{isLogin:true,mid:123}});};", encoding="utf-8")
            (tools / "lib/dm-history.mjs").write_text(
                "export const readHistory = async peer => {const row = "
                "{sender:peer, type:1, key:'m', ts:4, text:'fixture'};"
                "const proof = {sender:peer,type:1,key:'proof',ts:5,text:'/link '+ 'a'.repeat(43)};"
                "return {all:[row, proof, {...proof, key:'other', sender:'999'},"
                "{...proof, key:'withdrawn'}, {sender:peer,type:5,key:'notice',ts:6,withdrawn:'withdrawn'}],"
                "messages:[row]};};", encoding="utf-8")
            reader = WhalePrivateReader(tools=tools, profile=profile, bot="123")
            first = await reader.fetch(bot="123", peer="456", cursor=None)
            self.assertEqual(first.messages, ())
            second = await reader.fetch(bot="123", peer="456", cursor=first.cursor)
            self.assertEqual(second.messages[0]["key"], "m")
            with self.assertRaises(PermissionError):
                await reader.fetch(bot="999", peer="456", cursor=None)
            self.assertEqual(await reader.binding_proofs(bot="123", peer="456"),
                             ({"digest": hashlib.sha256(b"a"*43).hexdigest(), "ts": 5},))



class BiliDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_ingress_completion_and_blocks_unknown_replay(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fat_fish.communication.runtime import CommunicationRuntime
        from fat_fish.external_platform.bili_poller import BiliPrivatePoller

        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            inbox = BiliInbox(path / "dm.db")
            scope = dict(instance="fixture", bot="123", peer="456")
            rows = (dict(sender="456", type=1, key="first", ts=1, text="one"),
                    dict(sender="456", type=1, key="second", ts=2, text="two"))
            inbox.stage(**scope, expected_cursor=None, next_cursor="seed", rows=rows)
            runtime = CommunicationRuntime(None, path / "seen.db")
            runtime.seen.open()
            try:
                runtime.authorize = lambda _: SimpleNamespace(principal_id="fixture-user")
                first, second = inbox.pending(**scope)
                self.assertIsNotNone(runtime.admit(first))
                self.assertTrue(runtime.finish_receive(first, "completed"))
                self.assertIsNotNone(runtime.admit(second))
                self.assertTrue(runtime.finish_receive(second, "unknown"))
                handler = AsyncMock()
                poller = BiliPrivatePoller(inbox, fetch_page=AsyncMock(), authorize=AsyncMock(return_value=True))
                self.assertEqual(await poller.deliver_ready(**scope, runtime=runtime, handle=handler), 1)
                handler.assert_not_awaited()
                self.assertEqual([event.message_id for event in inbox.pending(**scope)], ["second"])
            finally:
                runtime.seen.close()




    async def test_bili_ingress_uses_shared_chat_memory_and_native_ledger(self):
        import asyncio
        import hashlib
        from contextlib import ExitStack
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, NativeReplyReceipt, ProviderId
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.external_platform.bili_poller import BiliDmService, BiliPrivatePage
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.memory.runtime import Evidence
        from test_communication import NativeEvent

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            path = Path(tmp)
            gateway = PlatformGateway(private=path)
            runtime = gateway.communication()
            qq = ProviderId("qq", "fixture")
            owner = Account(qq, "100")
            directory = runtime.identities
            directory.confirm_owner_challenge(owner, directory.issue_owner_challenge(owner))
            principal = directory.principal_id(owner)
            address = ProviderId("bilibili", "fixture")
            peer = Account(address, "456")
            token = directory.invite(owner, owner, peer, context="fixture")
            directory.confirm_scoped_invitation(peer, hashlib.sha256(token.encode()).hexdigest(), "fixture",
                                                directory.clock(), authorize=lambda: True)
            runtime.register(BiliInboxProvider(address, "123"))
            await runtime.enable(address)
            runtime.seen.open()
            cleanup.callback(runtime.seen.close)
            inbox = BiliInbox(path / "inbox.db")
            access = BiliAccessStore(path / "policy.db", "123")
            fetch = AsyncMock(return_value=BiliPrivatePage("123", "456", "initial", ()))
            reader = SimpleNamespace(verify_reply=AsyncMock(return_value=False))
            publisher = SimpleNamespace(reply=AsyncMock(return_value=("987", 100)))
            qq_room = Conversation(qq, "900", ChatKind.PRIVATE, "100", "100")
            scope = gateway.memory_bridge.scope(qq_room, principal)
            memory = SimpleNamespace(
                enabled=AsyncMock(return_value=True),
                recall=AsyncMock(return_value=(Evidence("m", "QQ 保存的验收偏好", "e", "chat", 1, True,
                                                        scope.namespace, 1),)),
                evidence_active=AsyncMock(return_value=True),
                submit=AsyncMock(),
            )
            gateway.memory_bridge.runtime = memory
            staged, shared = [], []

            def create(message, publisher, reader, done):
                event = NativeEvent(platform="bilibili", instance="fixture", sender="456", bot="123",
                                    ident=message.message_id, text=message.text, thread="123/456")
                event.set_extra("_ffa_bili_native_completion", done)
                staged.append(message)

                async def send(result, allowed):
                    self.assertTrue(await allowed(preflight=True))
                    self.assertTrue(await allowed())
                    ident, stamp = await publisher.reply("456", result, allowed)
                    event.native_reply = ident, result, stamp
                    return NativeReplyReceipt(ident, False)

                async def verify(receipt):
                    self.assertEqual(receipt.message_id, event.native_reply[0])
                    return await reader.verify_reply("456", *event.native_reply)

                event.fenced_send = send
                event.verify_fenced_reply = verify
                return event

            async def downstream(event):
                request = SimpleNamespace(system_prompt="")
                await gateway.memory_bridge.augment(event, request)
                self.assertIn("QQ 保存的验收偏好", request.system_prompt)
                self.assertEqual(event.get_extra("_ffa_platform_admission").principal_id, principal)
                shared.append(request)
                await event.send("合成回复")

            pipelines = []

            def enqueue(event):
                pipelines.append(asyncio.create_task(gateway.run(event, lambda: downstream(event))))

            gateway.context = SimpleNamespace(get_event_queue=lambda: SimpleNamespace(put_nowait=enqueue))

            async def chat(message, admission, allowed):
                await gateway._dispatch_bili_chat(message, admission, allowed, publisher, reader)

            service = BiliDmService(instance="fixture", access=access, inbox=inbox, fetch_page=fetch,
                                    authorize_scope=AsyncMock(return_value=True), handle=chat, native=True)
            gateway._external_dm = service
            with patch("fat_fish.adapters.bili_astrbot_native.create_chat_event", side_effect=create):
                self.assertIsNone(access.dm_revision("456"))
                await service.poll_once(runtime)
                self.assertIsNotNone(access.dm_revision("456"))
                fetch.return_value = BiliPrivatePage("123", "456", "fresh",
                                                     (dict(sender="456", type=1, key="first", ts=1, text="普通验收私信"),))
                await service.poll_once(runtime)
                await service.poll_once(runtime)
                event = staged[0]
                reply_scope = "reply:" + event.conversation.storage_key
                self.assertEqual(runtime.seen.delivery(reply_scope, event.event_id + ":1"), "uncertain")
                publisher.reply.assert_awaited_once()
                memory.submit.assert_not_awaited()
                self.assertEqual(inbox.pending("fixture", "123", "456"), [])

                reader.verify_reply.return_value = True
                fetch.return_value = BiliPrivatePage("123", "456", "matched",
                                                     (dict(sender="456", type=1, key="second", ts=2, text="记忆验收信息"),))
                await service.poll_once(runtime)
                await asyncio.gather(*pipelines)
                event = staged[-1]
                self.assertEqual(runtime.seen.delivery(reply_scope, event.event_id + ":1"), "submitted")
                self.assertEqual(len(shared), 2)
                self.assertEqual(memory.recall.await_args.args[1], (scope,))
                memory.submit.assert_awaited_once()
                self.assertEqual(memory.submit.await_args.args[0].scope, scope)
                self.assertTrue(gateway.memory_bridge.authorize_source(
                    gateway.memory_bridge.authorization_ref(event), principal))

                source_question = dict(sender="456", type=1, key="source", ts=3,
                                       text="刚才的记忆在哪个平台记录？")
                fetch.return_value = BiliPrivatePage("123", "456", "source", (source_question,))
                await service.poll_once(runtime)
                await asyncio.gather(*pipelines)
                self.assertEqual(len(shared), 2)
                self.assertIn("记录平台：无法确认", publisher.reply.await_args.args[1])
                memory.submit.assert_awaited_once()

                access.change("456", "grant-read", authorize_owner=lambda: True)
                access.change("456", "revoke-dm", authorize_owner=lambda: True)
                await service.poll_once(runtime)
                self.assertIsNone(access.dm_revision("456"))
                self.assertIsNone(inbox.cursor("fixture", "123", "456"))
                self.assertTrue(access.resolve("456", authenticated=True, owner=True)["may_read"])
                self.assertFalse(gateway.memory_bridge.authorize_source(
                    gateway.memory_bridge.authorization_ref(event), principal))
            self.assertIsNone(gateway._external_reads)
            await runtime.stop_all()

    async def test_dm_publisher_checks_immediately_before_the_bound_submit(self):
        import shutil
        from pathlib import Path
        from unittest.mock import AsyncMock
        from fat_fish.communication.model import NotSubmitted
        from fat_fish.external_platform.bili_dm_reply import WhalePrivatePublisher

        if shutil.which("node") is None:
            self.skipTest("Node is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = root / "tools"
            profile = root / "profile"
            fixtures = {
                "tools/commands/dm.mjs": "",
                "tools/lib/cred.mjs": '''export const loadCred = () => ({sessdata:'synthetic-not-a-cookie',bili_jct:'0'.repeat(32)})
export const looksLikeJct = () => true''',
                "tools/lib/msgfeed.mjs": "export const makeHeaders = () => ({})",
                "tools/lib/json-exact.mjs": "export const exactJson = response => response.json()",
                "tools/lib/traffic.mjs": '''import { appendFileSync, existsSync } from 'node:fs'
import path from 'node:path'
export async function guardedFetch(url, options) {
  if (url === 'https://api.bilibili.com/x/web-interface/nav' && options.redirect === 'error')
    return Response.json({code:0,data:{isLogin:true,mid:123}})
  if (url === 'https://api.bilibili.com/x/relation?fid=456')
    return new Response(JSON.stringify({code:0,data:{mid:456,attribute:6}}))
  if (url !== 'https://api.vc.bilibili.com/web_im/v1/web_im/send_msg' || options.method !== 'POST')
    throw Error('Unexpected route')
  const msg = new URLSearchParams(options.body)
  if (msg.get('msg[sender_uid]') !== '123' || msg.get('msg[receiver_id]') !== '456' ||
      JSON.parse(msg.get('msg[content]')).content !== 'fixture') throw Error('Unexpected payload')
  appendFileSync(path.join(process.env.USERPROFILE,'submissions.txt'), 'one\\n')
  if (existsSync(path.join(process.env.USERPROFILE,'fixture-reject')))
    return new Response(JSON.stringify({code:-412,message:'fixture response hidden'}), {status:429})
  return new Response(JSON.stringify({code:0,data:{msg_key_str:'98765432109876543'}}))
}''',
                "profile/.bili-ai/credentials.json": "{}",
            }
            for name, body in fixtures.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            publisher = WhalePrivatePublisher(tools=tools, profile=profile, bot="123")
            with self.assertRaises(NotSubmitted):
                await publisher.reply("456", "fixture", AsyncMock(return_value=False))
            submissions = profile / "submissions.txt"
            self.assertFalse(submissions.exists())
            allowed = AsyncMock(return_value=True)
            ident, stamp = await publisher.reply("456", "fixture", allowed)
            self.assertEqual(ident, "98765432109876543")
            self.assertGreater(stamp, 0)
            self.assertEqual(submissions.read_text().splitlines(), ["one"])
            allowed.assert_awaited_once()
            (profile / "fixture-reject").touch()
            with self.assertLogs("fat_fish.external_platform.bili_dm_reply", level="WARNING") as logs:
                with self.assertRaises(OSError):
                    await publisher.reply("456", "fixture", allowed)
            self.assertIn("http=429, code=-412", logs.output[0])
            self.assertNotIn("fixture response hidden", logs.output[0])
            self.assertEqual(submissions.read_text().splitlines(), ["one", "one"])

    async def test_background_failed_read_waits_for_native_ack_gap_before_dispatch(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, NotSubmitted, ProviderId
        from fat_fish.external_platform.bili_dm_reply import WhalePrivatePublisher
        from fat_fish.external_platform.bili_poller import WhalePrivateReader
        from fat_fish.gateway.dedup import SeenMessages
        from fat_fish.gateway.platform_gateway import PlatformGateway

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = root / "tools"
        (tools / "commands").mkdir(parents=True)
        (tools / "commands" / "dm.mjs").touch()
        (tools / "bili.mjs").touch()
        profile = root / "profile"
        profile.mkdir()
        self.enterContext(patch.dict("os.environ", {
            "FFA_BILI_BOT_UID": "123", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
            "FFA_BILI_WHALE_CLI": str(tools / "bili.mjs"), "FFA_BILI_WHALE_PROFILE_DIR": str(profile),
        }))
        gateway = PlatformGateway(private=root)
        address = ProviderId("bilibili", "fixture")
        room = Conversation(address, "123", ChatKind.PRIVATE, "456", "dm")
        service = gateway._configured_bili_dm({address: (SimpleNamespace(provider_id="bilibili-inbox"), "123", {})})
        clock = [100.0]
        seen = SeenMessages(root / "seen.sqlite3", clock=lambda: clock[0])
        seen.open()
        self.addCleanup(seen.close)
        body = "【系统】本次 B 站读取未取得可核验结果。"
        admission = SimpleNamespace(principal_id="owner")

        async def transport_reply(peer, content, allowed):
            self.assertEqual((peer, content, clock[0]), ("456", body, 160.0))
            self.assertTrue(await allowed())
            return "400", 160

        async def submit_reply(event, current_admission, sequence, submit, **options):
            self.assertEqual((current_admission, sequence), (admission, "bili-read"))
            receipt = await submit(lambda: self.assertTrue(options["commit"]()))
            self.assertTrue(await options["verify_receipt"](receipt))
            return receipt

        runtime = SimpleNamespace(seen=seen, reply=AsyncMock(side_effect=submit_reply))
        for case in ("deliver", "revoked", "expired"):
            with self.subTest(case=case):
                clock[0] = 100.0
                message = MessageEvent(room, Account(address, "456"), case, 0, "")
                scope, operation = f"reply:{room.storage_key}", f"{message.event_id}:1"
                self.assertTrue(seen.begin_delivery(scope, operation))
                self.assertTrue(seen.finish_delivery(scope, operation, "submitted", receipt="300"))
                self.assertEqual(seen.delivery_receipt_time(scope, operation), 100.0)
                clock[0] = 114.0
                waits = []
                revoked = False

                async def sleep(seconds):
                    nonlocal revoked
                    waits.append(seconds)
                    clock[0] += seconds
                    revoked = case == "revoked"

                def allowed():
                    return not revoked and (case != "expired" or clock[0] < 140)

                runtime.reply.reset_mock()
                with patch("fat_fish.external_platform.bili_dm_reply.asyncio.sleep", side_effect=sleep), patch.object(
                    WhalePrivatePublisher, "reply", side_effect=transport_reply,
                ) as transport, patch.object(WhalePrivateReader, "verify_reply", AsyncMock(return_value=True)):
                    if case == "deliver":
                        await service.task_reply(runtime, message, admission, body, allowed)
                        self.assertEqual(waits, [30, 16])
                        runtime.reply.assert_awaited_once()
                        transport.assert_awaited_once()
                    else:
                        with self.assertRaises(NotSubmitted):
                            await service.task_reply(runtime, message, admission, body, allowed)
                        self.assertEqual(waits, [30])
                        runtime.reply.assert_not_awaited()
                        transport.assert_not_awaited()

    def test_background_reply_uses_independent_pinned_gap_configuration(self):
        from fat_fish.external_platform.bili_dm_reply import WhalePrivatePublisher

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "commands").mkdir()
        (root / "commands" / "dm.mjs").touch()
        config = root / "dsh" / "bili-whale.config.json"
        config.parent.mkdir()
        publisher = WhalePrivatePublisher(tools=root, profile=root, bot="123")
        self.assertEqual(publisher.reply_gap_seconds(), 60)
        config.write_text('{"risk":{"dmGapSec":90}}', encoding="utf-8")
        self.assertEqual(publisher.reply_gap_seconds(), 90)
        config.write_text('{"risk":{"dmGapSec":0}}', encoding="utf-8")
        self.assertEqual(publisher.reply_gap_seconds(), 0)

    async def test_service_regrant_rebaselines_and_drops_old_staged_text(self):
        from unittest.mock import AsyncMock
        from fat_fish.communication.runtime import CommunicationRuntime
        from fat_fish.communication.model import Account, ProviderId
        from fat_fish.communication.registry import ProviderRegistry
        from fat_fish.core.identity import IdentityDirectory
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_poller import BiliDmService, BiliPrivatePage

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            access = BiliAccessStore(path / "policy.db", "123")
            inbox = BiliInbox(path / "inbox.db")
            scope = dict(instance="fixture", bot="123", peer="456")
            page = BiliPrivatePage("123", "456", "fresh", ())
            fetch = AsyncMock(return_value=page)
            identities = IdentityDirectory(path / "identity.db")
            owner = Account(ProviderId("qq", "fixture"), "100")
            owner_principal = identities.confirm_owner_challenge(owner, identities.issue_owner_challenge(owner))
            runtime = CommunicationRuntime(identities, path / "seen.db")
            address = ProviderId("bilibili", "fixture")
            manifest = ProviderRegistry(path / "unused.json").discover()["bilibili-inbox"]
            provider = manifest.create(address, "123", {}, None)
            self.assertIsInstance(provider, BiliInboxProvider)
            runtime.register(provider)
            self.assertTrue(await runtime.enable(address))
            runtime.seen.open()
            try:
                async def chat(message, admission, allowed):
                    self.assertTrue(await allowed())
                    self.assertEqual(admission.principal_id, owner_principal)
                    self.assertEqual(identities.resolve_principal(message.sender)[0], admission.principal_id)

                handle = AsyncMock(side_effect=chat)
                service = BiliDmService(instance="fixture", access=access, inbox=inbox,
                                        fetch_page=fetch, authorize_scope=AsyncMock(return_value=True), handle=handle)
                await service.poll_once(runtime)
                fetch.assert_not_awaited()
                import hashlib
                peer = Account(address, "456")
                token = identities.invite(owner, owner, peer, context="fixture")
                identities.confirm_scoped_invitation(peer, hashlib.sha256(token.encode()).hexdigest(), "fixture",
                                                     identities.clock(), authorize=lambda: True)
                await service.poll_once(runtime)
                fetch.assert_awaited_once_with(bot="123", peer="456", cursor=None)
                old = dict(sender="456", type=1, key="before", ts=5, text="old private text")
                generation = access.dm_revision("456")
                self.assertTrue(inbox.stage(**scope, expected_cursor="fresh", next_cursor="old", rows=(old,),
                                            grant_revision=generation))
                identities.unlink(owner, peer)
                await service.poll_once(runtime)
                self.assertEqual(inbox.pending(**scope), [])
                self.assertIsNone(inbox.cursor(**scope))
                self.assertFalse(inbox.stage(**scope, expected_cursor=None, next_cursor="stale", rows=(old,),
                                             grant_revision=generation))
                with inbox.transaction() as db:
                    self.assertEqual(db.execute("SELECT text FROM bili_dm_event WHERE id='before'").fetchone()[0], "")
                await service.poll_once(runtime)
                fetch.assert_awaited_once()
                token = identities.invite(owner, owner, peer, context="fixture")
                identities.confirm_scoped_invitation(peer, hashlib.sha256(token.encode()).hexdigest(), "fixture",
                                                     identities.clock(), authorize=lambda: True)
                await service.poll_once(runtime)
                self.assertEqual(fetch.await_args.kwargs["cursor"], None)
                self.assertEqual(inbox.pending(**scope), [])
                handle.assert_not_awaited()
                fresh = dict(sender="456", type=1, key="after", ts=6, text="new authorized text")
                fetch.return_value = BiliPrivatePage("123", "456", "next", (fresh,))
                await service.poll_once(runtime)
                handle.assert_awaited_once()
                msg, admission, allowed = handle.await_args.args
                self.assertEqual(msg.text, "new authorized text")
                self.assertIsNone(runtime.authorize(msg))
                access.change("456", "revoke", authorize_owner=lambda: True)
                self.assertFalse(await allowed())
            finally:
                runtime.seen.close()
