import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.image_publication import ImagePublication, image_description
from fat_fish.external_platform.publication import PublicationStore


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2Zt8AAAAASUVORK5CYII=")
CDN = "https://i0.hdslb.com/bfs/new_dyn/verified.png"
NATIVE = "9000000000123456789"


class ImagePublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "ledger.db"
        self.clock = 1000
        self.store = PublicationStore(self.path, clock=lambda: self.clock)
        self.payload = {"body": "fixture body", "audience": "public", "kind": "bilibili_dynamic_image",
                        "account": "42", "media": [image_description(PNG)]}
        self.version, self.digest = self.store.save("owner", "fixture", self.payload, previous_version=0, image=PNG)
        self.owner = True
        self.public_detail = AsyncMock()
        self.stages = []

    def _authorize(self):
        return self.owner

    def _approve(self):
        self.assertTrue(self.store.previewed("owner", "fixture", self.version, self.digest,
                                            artifact=("pdf", "a" * 64)))
        self.assertTrue(self.store.approve("owner", "fixture", self.version, self.digest,
                                          "confirm-event", expires=self.clock + 240))

    def _detail(self, src):
        return {"code": 0, "data": {"item": {"id_str": NATIVE, "type": "DYNAMIC_TYPE_DRAW", "modules": {
            "module_author": {"mid": 42, "pub_ts": 1000},
            "module_dynamic": {"desc": {"text": self.payload["body"]}, "major": {
                "type": "MAJOR_TYPE_DRAW", "draw": {"items": [{"src": src, "width": 1, "height": 1}]}},
            },
        }}}}

    async def _tool(self, body, content, *, width, height, authorize):
        self.assertEqual((body, content, width, height), ("fixture body", PNG, 1, 1))
        for stage in ("upload", "create"):
            authorize("42", stage)
            self.stages.append(stage)
        return {"id": NATIVE, "image": CDN}

    async def _dispatch(self, service, content=PNG):
        return await service.dispatch_manual("owner", "fixture", self.version, self.digest,
                                             content=content, authorize=self._authorize)

    async def test_exact_approved_bytes_and_restart_readback(self):
        service = ImagePublication(self.store, self._tool, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self._approve()
        self.assertEqual(await self._dispatch(service, PNG + b"changed"), "not_claimed")
        self.public_detail.return_value = self._detail(CDN.replace("verified", "other"))
        self.assertEqual(await self._dispatch(service), "unknown")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.assertEqual(self.stages, ["upload", "create"])
        self.assertEqual(self.store.pending_image_submission("owner", "fixture", self.version, self.digest), CDN)
        self.public_detail.return_value = self._detail(CDN)
        reopened = PublicationStore(self.path, clock=lambda: self.clock)
        service = ImagePublication(reopened, None, self.public_detail, "42")
        self.assertEqual(await service.reconcile("owner", "fixture", self.version, self.digest,
                                                 authorize=self._authorize), "succeeded")
        self.assertEqual(self.stages, ["upload", "create"])

    async def test_revocation_after_upload_preserves_unknown_without_create(self):
        async def revoke_after_upload(body, content, *, width, height, authorize):
            authorize("42", "upload")
            self.stages.append("upload")
            self.owner = False
            try:
                authorize("42", "create")
            except PermissionError:
                raise OSError("interrupted") from None
            self.fail("Create unexpectedly authorized")

        self._approve()
        service = ImagePublication(self.store, revoke_after_upload, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "unknown")
        self.owner = True
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.assertEqual(self.stages, ["upload"])
        self.public_detail.assert_not_awaited()

    async def test_expired_asset_is_inaccessible_and_prevents_dispatch(self):
        self.clock += 86300
        self._approve()
        self.clock += 120
        self.assertIsNone(self.store.image_asset("owner", "fixture", self.version, self.digest))
        service = ImagePublication(self.store, self._tool, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.store.expire_image_assets()
        self.assertIsNone(self.store.image_asset("owner", "fixture", self.version, self.digest))
        self.assertEqual(self.stages, [])

    async def test_only_create_stage_can_settle_an_explicit_csrf_rejection(self):
        from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected

        async def rejected(body, content, *, width, height, authorize):
            authorize("42", "upload")
            authorize("42", "create")
            raise DynamicCsrfRejected

        self._approve()
        submit = AsyncMock(side_effect=rejected)
        service = ImagePublication(self.store, submit, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "failed")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        submit.assert_awaited_once()
        self.public_detail.assert_not_awaited()

    async def test_preflight_tool_rejection_can_be_classified_without_attempt(self):
        self._approve()
        service = ImagePublication(self.store, AsyncMock(side_effect=NotSubmitted("preflight")),
                                   self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_submitted")
        self.public_detail.assert_not_awaited()


    async def test_fixed_bridge_only_classifies_authorized_csrf_rejection(self):
        from unittest.mock import patch
        from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected, WhaleTextPublisher

        home = self.path.parent
        (home / "commands").mkdir()
        (home / "commands/dynamic.mjs").touch()
        (home / ".bili-ai").mkdir()
        (home / ".bili-ai/credentials.json").touch()
        client = WhaleTextPublisher(home, home, "42")
        for code, approved in ((-111, True), (-111, False), (-352, True), (0, True)):
            with self.subTest(code=code, approved=approved):
                def transport(*args, reverse, **kwargs):
                    class Scope:
                        async def __aenter__(self):
                            return self

                        async def __aexit__(self, *error):
                            pass

                        async def call(self, method, params):
                            if approved:
                                await reverse({"id": "authorize", "method": "publication/authorize",
                                               "params": {"uid": "42"}})
                            return {"status": "unknown", "platform": {"http": 200, "code": code}}

                    return Scope()

                with patch("fat_fish.external_platform.bili_dynamic_post.DshStdio", transport), patch(
                    "fat_fish.external_platform.bili_dynamic_post.whale_tool_environment", return_value={},
                ):
                    if approved and code == -111:
                        with self.assertRaises(DynamicCsrfRejected):
                            await client.submit("fixture body", lambda _: None)
                    else:
                        self.assertIsNone(await client.submit("fixture body", lambda _: None))


class ImagePublicationCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_preview_replacement_and_exact_dispatch(self):
        import os
        import re
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, Media, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = object.__new__(PlatformGateway)
        gateway.path = Path(folder) / "ffa.db"
        gateway._send_command_receipt = AsyncMock(return_value="submitted")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
        sender = Account(provider, "actor")
        slot = SimpleNamespace(provider=SimpleNamespace(capabilities={Capability.IMAGE, Capability.MEDIA}))
        runtime = SimpleNamespace(authorize=lambda _: owner, connections={provider: slot})
        delivered = []
        attachment = Media("image", "fixture")
        replacement = PNG + b"distinct test bytes"
        source = AsyncMock(side_effect=[PNG, replacement])

        async def deliver(actor, target, outgoing, token, *, recheck):
            self.assertEqual((actor, target), (sender, room))
            self.assertTrue(recheck())
            path = Path(outgoing.media[0].reference)
            self.assertTrue(path.exists())
            delivered.append((path, path.read_bytes(), outgoing.text))
            return len(delivered) > 1

        runtime.send = AsyncMock(side_effect=deliver)

        async def command(text, event_id, media=()):
            msg = SimpleNamespace(text=text, event_id=event_id, media=media, conversation=room, sender=sender)
            return await gateway._bili_command(runtime, msg, owner, text.split(), object())

        def confirm(index):
            return re.search(r"/bili publish approve .*", delivered[index][2]).group()

        with patch.dict(os.environ, {"FFA_BILI_BOT_UID": "42"}), patch(
                "fat_fish.gateway.publication_image.publication_image", new=source):
            result = await command("/bili publish draft 完整正文", "draft", (attachment,))
            self.assertIn("未确认完整预览送达", result)
            self.assertEqual(delivered[0][1], PNG)
            self.assertIn("尚未完成预览", await command(confirm(0), "early-confirm"))
            self.assertIsNone(await command("/bili publish preview draft text", "full-preview"))
            self.assertIn("已记录", await command(confirm(1), "confirm"))
            self.assertIsNone(await command("/bili publish edit draft 1 新版", "replace", (attachment,)))
            self.assertEqual(delivered[2][1], replacement)
            self.assertFalse(any(path.exists() for path, _, _ in delivered))
            self.assertIn("已经修改", await command(confirm(1), "stale-confirm"))
            self.assertIn("已记录", await command(confirm(2), "current-confirm"))
            send = confirm(2).replace(" publish approve ", " publish send ")
            self.assertIn("尚未启用", await command(send, "disabled"))
            dispatch = AsyncMock(return_value="unknown")
            gateway._bili_image_publication = lambda ledger, for_send: SimpleNamespace(dispatch_manual=dispatch)
            self.assertIn("不要重发", await command(send, "effect"))
            self.assertEqual(dispatch.await_args.kwargs["content"], replacement)
            self.assertEqual(dispatch.await_args.args[2], 2)
        gateway._send_command_receipt.assert_not_awaited()

    async def test_onebot_preview_requires_native_message_id_and_uses_current_route(self):
        from types import SimpleNamespace
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.communication.model import ChatKind, Conversation, Media, NotSubmitted, Outgoing, ProviderId

        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "fixture.png"
        path.write_bytes(PNG)
        platform = object.__new__(OneBotCommunication)
        platform.bot = "42"
        room = Conversation(ProviderId("qq", "fixture"), "42", ChatKind.PRIVATE, "73", "73")
        platform.routes = {room: "origin"}
        platform.healthy = AsyncMock(return_value=True)
        api = AsyncMock(side_effect=[{}, {"message_id": "123"}])
        platform.context = SimpleNamespace(platform_instance=lambda: SimpleNamespace(
            get_client=lambda: SimpleNamespace(call_action=api)))
        outgoing = Outgoing("完整预览", (Media("image", str(path), "image/png"),))
        with self.assertRaises(NotSubmitted):
            await platform.send_checked(room, outgoing, lambda: False)
        api.assert_not_awaited()
        with self.assertRaises(ConnectionError):
            await platform.send_checked(room, outgoing, lambda: True)
        await platform.send_checked(room, outgoing, lambda: True)
        self.assertEqual(api.await_args.args, ("send_private_msg",))
        self.assertEqual(api.await_args.kwargs["user_id"], 73)
        self.assertEqual([segment["type"] for segment in api.await_args.kwargs["message"]], ["text", "image"])
