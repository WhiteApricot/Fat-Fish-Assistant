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


class BiliPollerTests(unittest.IsolatedAsyncioTestCase):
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
                "return {all:[row],messages:[row]};};", encoding="utf-8")
            reader = WhalePrivateReader(tools=tools, profile=profile, bot="123")
            first = await reader.fetch(bot="123", peer="456", cursor=None)
            self.assertEqual(first.messages, ())
            second = await reader.fetch(bot="123", peer="456", cursor=first.cursor)
            self.assertEqual(second.messages[0]["key"], "m")
            with self.assertRaises(PermissionError):
                await reader.fetch(bot="999", peer="456", cursor=None)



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




    async def test_ordinary_reply_uses_existing_persona_and_fenced_native_ledger(self):
        from contextlib import ExitStack
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ProviderId
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_communication import BiliInboxProvider
        from fat_fish.external_platform.bili_poller import BiliDmService, BiliPrivatePage
        from fat_fish.gateway.platform_gateway import PlatformGateway

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            path = Path(tmp)
            gateway = PlatformGateway(private=path)
            runtime = gateway.communication()
            owner = Account(ProviderId("qq", "fixture"), "100")
            runtime.identities.confirm_owner_challenge(owner, runtime.identities.issue_owner_challenge(owner))
            address = ProviderId("bilibili", "fixture")
            runtime.register(BiliInboxProvider(address, "123"))
            await runtime.enable(address)
            runtime.seen.open()
            cleanup.callback(runtime.seen.close)
            inbox = BiliInbox(path / "inbox.db")
            access = BiliAccessStore(path / "policy.db", "123")
            fetch = AsyncMock(return_value=BiliPrivatePage("123", "456", "initial", ()))
            reader = SimpleNamespace(verify_reply=AsyncMock(return_value=False))

            async def send(peer, text, allowed):
                self.assertEqual((peer, text), ("456", "合成回复"))
                self.assertTrue(await allowed())
                return "987", 100

            publisher = SimpleNamespace(reply=AsyncMock(side_effect=send))
            recorded = []

            async def chat(message, admission, allowed):
                recorded.append(message)
                await gateway._handle_bili_dm(message, admission, allowed, publisher, reader)

            service = BiliDmService(instance="fixture", access=access, inbox=inbox,
                                    fetch_page=fetch, authorize_scope=AsyncMock(return_value=True), handle=chat)
            access.change("456", "grant-dm", authorize_owner=lambda: True)
            await service.poll_once(runtime)
            rows = (dict(sender="456", type=1, key="first", ts=1, text="合成私信"),)
            fetch.return_value = BiliPrivatePage("123", "456", "fresh", rows)
            with patch("fat_fish.gateway.platform_gateway.render", AsyncMock(return_value="合成回复")) as render:
                await service.poll_once(runtime)
                await service.poll_once(runtime)
                render.assert_awaited_once()
                self.assertIn("123/bilibili/456", render.await_args.args[1])
            self.assertIsNone(gateway._external_reads)
            self.assertEqual(len(recorded), 1)
            event = recorded[0]
            scope = "reply:" + event.conversation.storage_key
            self.assertEqual(runtime.seen.delivery(scope, event.event_id + ":1"), "uncertain")
            reader.verify_reply.assert_awaited_once_with("456", "987", "合成回复", 100)
            publisher.reply.assert_awaited_once()
            self.assertEqual(inbox.pending("fixture", "123", "456"), [])

            async def verify(peer, ident, text, timestamp):
                event = recorded[-1]
                self.assertEqual(runtime.seen.delivery(scope, event.event_id + ":1"), "uncertain")
                return True

            reader.verify_reply.side_effect = verify
            fetch.return_value = BiliPrivatePage("123", "456", "matched",
                                                 (dict(sender="456", type=1, key="second", ts=2, text="合成私信"),))
            with patch("fat_fish.gateway.platform_gateway.render", AsyncMock(return_value="合成回复")):
                await service.poll_once(runtime)
            self.assertEqual(runtime.seen.delivery(scope, recorded[-1].event_id + ":1"), "submitted")

            async def render_after_revoke(*args, **kwargs):
                access.change("456", "revoke", authorize_owner=lambda: True)
                return "合成回复"

            fetch.return_value = BiliPrivatePage("123", "456", "revoking",
                                                 (dict(sender="456", type=1, key="third", ts=3, text="合成私信"),))
            with patch("fat_fish.gateway.platform_gateway.render", AsyncMock(side_effect=render_after_revoke)):
                await service.poll_once(runtime)
            self.assertEqual(publisher.reply.await_count, 2)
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
                "tools/lib/traffic.mjs": '''import { appendFileSync } from 'node:fs'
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
                    self.assertNotEqual(admission.principal_id, owner_principal)
                    self.assertEqual(identities.resolve_principal(message.sender)[0], admission.principal_id)

                handle = AsyncMock(side_effect=chat)
                service = BiliDmService(instance="fixture", access=access, inbox=inbox,
                                        fetch_page=fetch, authorize_scope=AsyncMock(return_value=True), handle=handle)
                await service.poll_once(runtime)
                fetch.assert_not_awaited()
                access.change("456", "grant-dm", authorize_owner=lambda: True)
                await service.poll_once(runtime)
                fetch.assert_awaited_once_with(bot="123", peer="456", cursor=None)
                old = dict(sender="456", type=1, key="before", ts=5, text="old private text")
                generation = access.dm_revision("456")
                self.assertTrue(inbox.stage(**scope, expected_cursor="fresh", next_cursor="old", rows=(old,),
                                            grant_revision=generation))
                access.change("456", "revoke", authorize_owner=lambda: True)
                service.discard_closed("456")
                self.assertEqual(inbox.pending(**scope), [])
                self.assertIsNone(inbox.cursor(**scope))
                self.assertFalse(inbox.stage(**scope, expected_cursor=None, next_cursor="stale", rows=(old,),
                                             grant_revision=generation))
                with inbox.transaction() as db:
                    self.assertEqual(db.execute("SELECT text FROM bili_dm_event WHERE id='before'").fetchone()[0], "")
                await service.poll_once(runtime)
                fetch.assert_awaited_once()
                access.change("456", "grant-dm", authorize_owner=lambda: True)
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
