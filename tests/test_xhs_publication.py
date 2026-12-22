import asyncio
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from fat_fish.commands.confirmation import PendingActions
from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.publication_preview import render_publication_preview
from fat_fish.external_platform.publication_word import read_publication_word_body
from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.external_platform.xhs_publication_transport import PublicationTransport
from fat_fish.gateway.xhs_publication import _rewrite, handle_publication
from fat_fish.tasks.xhs_publication import Note, Receipt, Scope, Work, XhsPublication


def picture(color):
    buf = BytesIO()
    Image.new("RGB", (48, 48), color).save(buf, "PNG")
    return buf.getvalue()


class Notes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 1000
        self.store = PublicationStore(self.root / "notes.db", lambda: self.now)
        self.allowed = True
        self.client = SimpleNamespace(upload=AsyncMock(side_effect=["a", "b"]),
                                      create=AsyncMock(return_value=None), works=AsyncMock(return_value=[]))
        self.scope = Scope("instance", "a" * 24, "owner", "session")
        self.service = XhsPublication(self.store, self.client, lambda *_: self.allowed)
        self.images = picture("red"), picture("blue")
        self.note = Note("游记", "正文", topics=("散步",))
        self.preview = self.service.save(self.scope, "op", self.note, self.images)
        self.work = Work("b" * 24, self.scope.account, self.now, self.note, ("a", "b"), "published")

    async def test_recovered_after_lost_response(self):
        self.client.create.side_effect = TimeoutError
        self.service.delivered(self.preview)
        with self.assertRaises(TimeoutError):
            await self.service.confirm(self.preview, "confirm")
        self.service = XhsPublication(self.store, self.client, lambda *_: True)
        self.assertEqual((await self.service.confirm(self.preview, "again")).state, "unknown")
        for works in ([], [self.work, replace(self.work, native_id="c"*24)],
                      [replace(self.work, media_ids=("b", "a"))], [replace(self.work, created_at=10)],
                      [replace(self.work, account="other")], [replace(self.work, note=Note("游记", "旧正文"))]):
            self.client.works.return_value = works
            self.assertEqual(await self.service.reconcile(self.scope, "op"), Receipt("unknown"))
        self.client.works.return_value = [self.work]
        self.assertEqual(await self.service.reconcile(self.scope, "op"), Receipt("private", self.work.native_id))
        self.client.create.assert_awaited_once()

    async def test_public_is_independently_verified(self):
        note = replace(self.note, visibility="public")
        preview = self.service.save(self.scope, "op", note, self.images, 1)
        self.service.delivered(preview)
        self.client.create.return_value = self.work.native_id
        work = replace(self.work, note=note)
        self.client.works.return_value = [replace(work, state="pending")]
        self.assertEqual((await self.service.confirm(preview, "go")).state, "pending")
        for observed, state in [(work, "published"), (replace(work, public_verified=True), "public")]:
            self.client.works.return_value = [observed]
            self.assertEqual((await self.service.reconcile(self.scope, "op")).state, state)

    async def test_confirm_once(self):
        self.service.delivered(self.preview)
        self.client.works.return_value = [replace(self.work, state="rejected")]
        await asyncio.gather(*(self.service.confirm(self.preview, str(i)) for i in range(2)))
        self.client.create.assert_awaited_once_with(self.scope.account, self.note, ("a", "b"))
        self.assertEqual(self.service.status(self.scope, "op").state, "rejected")

    async def test_creator_failure_before_publication_release_records_not_submitted(self):
        self.client.create_checked = AsyncMock(side_effect=Unavailable("No native publish button"))
        self.service.delivered(self.preview)
        with self.assertRaises(Unavailable):
            await self.service.confirm(self.preview, "confirm")
        self.assertEqual(self.service.status(self.scope, "op").state, "not_submitted")
        self.client.create.assert_not_awaited()

    async def test_creator_missing_receipt_after_release_never_replays(self):
        async def submitted(account, note, media, recheck, release):
            recheck()
            release()
            raise TimeoutError

        self.client.create_checked = AsyncMock(side_effect=submitted)
        self.service.delivered(self.preview)
        with self.assertRaises(TimeoutError):
            await self.service.confirm(self.preview, "confirm")
        self.assertEqual((await self.service.confirm(self.preview, "replay")).state, "unknown")
        self.client.create_checked.assert_awaited_once()

    async def test_version_word_and_session(self):
        self.assertEqual((await self.service.confirm(self.preview, "no")).state, "draft")
        self.service.delivered(self.preview)
        self.now += 91
        self.assertEqual((await self.service.confirm(self.preview, "late")).state, "expired")
        with self.assertRaises(ValueError):
            self.service.preview(replace(self.scope, session="elsewhere"), "op")
        doc = render_publication_preview(self.root, self.preview.text, "word", editable=self.preview.editable)
        newer = self.service.save(self.scope, "op", self.note, self.images[::-1], 1)
        self.assertFalse(self.service.delivered(self.preview))
        with self.assertRaises(ValueError):
            read_publication_word_body(doc.read_bytes(), operation="op", version=2, digest=newer.digest)
        self.assertTrue(self.service.cancel(newer))
        self.assertIsNone(self.store.image_asset(*newer.binding))
        self.client.upload.assert_not_awaited()

    async def test_revoked_after_upload(self):
        async def upload(*args):
            self.allowed = False
            return "ref"
        self.client.upload.side_effect = upload
        self.service.delivered(self.preview)
        with self.assertRaises(PermissionError):
            await self.service.confirm(self.preview, "confirm")
        self.client.upload.assert_awaited_once()
        self.client.create.assert_not_awaited()
        self.assertEqual(self.service.status(self.scope, "op").state, "not_submitted")

    async def test_gateway_requires_delivered_preview(self):
        import base64
        sender = SimpleNamespace(storage_key="sender")
        room = SimpleNamespace(kind=ChatKind.PRIVATE, provider=SimpleNamespace(platform="lark"), storage_key="room")
        message = SimpleNamespace(conversation=room, sender=sender, event_id="request")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="p"))
        part = type("Image", (), {"file": "base64://" + base64.b64encode(self.images[0]).decode()})
        event = SimpleNamespace(get_messages=lambda: [part()])
        deliver = AsyncMock(return_value=None)
        gateway = SimpleNamespace(path=self.root / "gateway.db", pending=PendingActions(),
                                  _deliver_publication_preview=deliver)
        self.client.can_publish = lambda *_: True

        async def command(args):
            message.event_id = args
            return await handle_publication(gateway, message, "p", args, self.client, self.scope.account,
                                            self.root, runtime=runtime, event=event)

        self.assertIn("未送达", await command("publish draft 题目\n正文"))
        self.assertIn("重新预览", await command("confirm"))
        self.client.upload.assert_not_awaited()
        deliver.return_value = ("text", "receipt")
        self.assertIn("90", await command("publish edit visibility public"))
        self.assertEqual(gateway.pending.peek(("p", "sender"), "room")[1], "xhs-publish")
        self.assertIn("公开", deliver.await_args.args[4])
        self.assertIn("结果未知", await command("confirm"))
        self.client.create.assert_awaited_once()

    async def test_creator_transport(self):
        adapter = PublicationTransport()
        adapter.account = self.scope.account
        adapter.root = self.root
        note = replace(self.note, ai=False)
        self.assertFalse(adapter.can_publish(adapter.account, self.note))
        self.assertFalse(adapter.can_publish(adapter.account, replace(note, original=True)))
        self.assertFalse(adapter.can_publish("other", note))
        adapter.call = AsyncMock(return_value=[{"name": "散步", "id": "1"}, {"name": "散步", "id": "2"}])
        with self.assertRaises(Unavailable):
            await adapter.resolve_topics(note.topics)
        adapter.call = AsyncMock(side_effect=[
            [{"name": "散步", "id": "1"}], {"fileId": "file", "token": "test"}, None,
            {"note_id": self.work.native_id},
            {"notes": [{"id": self.work.native_id, "time": self.now, "is_private": True, "status": "published"}]},
        ])
        adapter.read = AsyncMock(return_value={
            "note_id": self.work.native_id, "user": {"user_id": adapter.account},
            "title": note.title, "desc": note.body, "tag_list": [{"type": "topic", "name": "散步"}],
            "image_list": [{"file_id": "file"}],
        })
        topics = await adapter.resolve_topics(note.topics)
        image = await adapter.upload(adapter.account, self.images[0])
        self.assertFalse(Path(adapter.call.await_args.args[3]).exists())
        self.assertEqual(await adapter.create(adapter.account, note, (image,), topics=topics), self.work.native_id)
        self.assertTrue(adapter.call.await_args.kwargs["is_private"])
        self.assertEqual(await adapter.works(adapter.account, self.now - 5),
                         [replace(self.work, note=note, media_ids=("file",))])

    async def test_expired_upload_recovers_without_create(self):
        self.service.delivered(self.preview)
        self.store.approve(*self.preview.binding, "first", expires=self.now + 90)
        self.store.claim(*self.preview.binding, authorize=lambda: True)
        self.now += 91
        self.assertEqual(await self.service.reconcile(self.scope, "op"), Receipt("not_submitted"))
        self.client.create.assert_not_awaited()

    async def test_missing_history_authorization_blocks_upload(self):
        draft = self.service.save(self.scope, "op", self.note, self.images, 1, reading_refs={"sample": [{}]})
        self.service.delivered(draft)
        with self.assertRaises(PermissionError):
            await self.service.confirm(draft, "confirm")
        self.client.upload.assert_not_awaited()

    async def test_rewrite_uses_only_public_query(self):
        self.service.bridge = SimpleNamespace(related_readings=AsyncMock(return_value=()))
        card = {"title": "散步", "desc": "古建筑", "public_verified": False, "note_id": "b"*24}
        self.client.read = AsyncMock(return_value=card)
        gateway, event = SimpleNamespace(context=None), SimpleNamespace(unified_msg_origin="chat")
        request = "from " + card["note_id"] + " 精简正文"
        with patch("fat_fish.gateway.xhs_publication.request_public_text", return_value="新稿") as model:
            with self.assertRaises(Unavailable):
                await _rewrite(self.service, gateway, event, self.note, request)
            model.assert_not_called()
            card["public_verified"] = True
            note, refs = await _rewrite(self.service, gateway, event, self.note, request)
            self.assertTrue(note.ai)
            self.assertEqual((note.body, refs), ("新稿", {}))
            self.service.bridge.related_readings.assert_awaited_once_with(
                "https://www.xiaohongshu.com/explore/" + card["note_id"], "散步", "古建筑")

    async def test_expired_assets_do_not_lock_new_drafts(self):
        self.now += 86401
        self.store.expire_image_assets()
        service = XhsPublication(self.store, self.client, lambda *_: True)
        service.save(self.scope, "next", self.note, self.images)
        self.assertEqual(service.latest(self.scope), "next")
        self.assertEqual(service.status(self.scope, "op"), Receipt("expired"))
