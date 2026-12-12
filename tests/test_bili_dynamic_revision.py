"""Tests for the independent edit approval, reservation, and readback."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from fat_fish.external_platform.dynamic_revision import DynamicRevision, DynamicRevisionStatus
from fat_fish.external_platform.publication import PublicationStore


def detail(text, *, owner="42", published=50):
    return {"code": 0, "data": {"item": {"id_str": "55", "type": "DYNAMIC_TYPE_WORD", "modules": {
        "module_author": {"mid": owner, "pub_ts": published},
        "module_dynamic": {"desc": {"text": text}, "major": None},
    }}}}


class DynamicRevisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = PublicationStore(Path(folder.name) / "ledger.db", clock=lambda: 100)
        self.reader = AsyncMock(return_value=detail("original"))
        self.submit = AsyncMock(side_effect=self.send)
        self.revision = DynamicRevision(self.ledger, self.reader, self.submit, account="42")

    async def send(self, payload, authorize):
        self.assertEqual(payload["target"], "55")
        self.assertEqual(payload["previous_body"], "original")
        await asyncio.to_thread(authorize, "42")

    def approve(self, version, digest, event):
        self.assertTrue(self.ledger.previewed("owner", "operation", version, digest))
        self.assertTrue(self.ledger.approve("owner", "operation", version, digest, event, expires=180))

    async def test_update_invalidates_old_approval_and_only_confirms_matching_public_revision(self):
        first = await self.revision.prepare_edit("owner", "operation", "55", "new draft", authorize=lambda: True)
        self.approve(*first, "first-approval")
        second = await self.revision.prepare_edit("owner", "operation", "55", "final draft",
                                                  authorize=lambda: True, previous_version=1)
        self.assertEqual(second[0], 2)
        self.assertNotEqual(second[1], first[1])
        self.assertEqual(await self.revision.dispatch("owner", "operation", *first, authorize=lambda: True),
                         "not_claimed")
        self.submit.assert_not_awaited()
        self.approve(*second, "second-approval")
        self.assertEqual(await self.revision.dispatch("owner", "operation", *second, authorize=lambda: True), "unknown")
        args = "owner", "operation", *second
        self.reader.return_value = detail("final draft", owner="47")
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "unknown")
        self.reader.return_value = detail("final draft", published=51)
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "unknown")
        self.reader.return_value = detail("final draft")
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "succeeded")
        self.submit.assert_awaited_once()
        self.assertEqual(await self.revision.dispatch(*args, authorize=lambda: True), "not_claimed")

    async def test_delete_checks_specific_gone_result_and_blocks_overlapping_revision(self):
        delete_version = await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        edit_version = await self.revision.prepare_edit("owner", "next", "55", "edited", authorize=lambda: True)
        self.approve(*delete_version, "delete-approval")
        self.assertTrue(self.ledger.previewed("owner", "next", *edit_version))
        self.assertTrue(self.ledger.approve("owner", "next", *edit_version, "edit-approval", expires=180))
        args = "owner", "operation", *delete_version
        self.reader.return_value = {"code": -404}
        self.assertEqual(await self.revision.dispatch(*args, authorize=lambda: True), "unknown")
        self.assertEqual(await self.revision.dispatch("owner", "next", *edit_version, authorize=lambda: True),
                         DynamicRevisionStatus.TARGET_PENDING)
        self.reader.return_value = {"http_status": 410, "dynamic_id": "77", "authentication": "anonymous"}
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "unknown")
        self.reader.return_value["dynamic_id"] = "55"
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "succeeded")
        self.submit.assert_awaited_once()

    async def test_unknown_edit_blocks_approved_delete_without_sending(self):
        edit = await self.revision.prepare_edit("owner", "operation", "55", "new text", authorize=lambda: True)
        self.approve(*edit, "edit-approval")
        self.assertIs(await self.revision.dispatch("owner", "operation", *edit, authorize=lambda: True),
                      DynamicRevisionStatus.UNKNOWN)
        delete = await self.revision.prepare_delete("owner", "delete", "55", authorize=lambda: True)
        self.assertTrue(self.ledger.previewed("owner", "delete", *delete))
        self.assertIs(await self.revision.dispatch("owner", "delete", *delete, authorize=lambda: True),
                      DynamicRevisionStatus.NOT_CLAIMED)
        self.assertTrue(self.ledger.approve("owner", "delete", *delete, "delete-approval", expires=180))
        self.assertIs(await self.revision.dispatch("owner", "delete", *delete, authorize=lambda: True),
                      DynamicRevisionStatus.TARGET_PENDING)
        self.assertEqual(self.ledger.operation_state("owner", "delete", *delete), "approved")
        self.assertIsNone(self.ledger.pending_submission("owner", "delete", *delete))
        self.assertIsNotNone(self.ledger.pending_submission("owner", "operation", *edit))
        self.submit.assert_awaited_once()

    async def test_delete_acceptance_reports_before_readback_and_preserves_freeze(self):
        async def accepted(payload, authorize):
            await self.send(payload, authorize)
            return {"status": "accepted", "platform": {"http": 200, "code": 0}}

        self.submit.side_effect = accepted
        revision = await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        self.approve(*revision, "delete-approval")
        self.reader.reset_mock()
        args = "owner", "operation", *revision
        self.assertIs(await self.revision.dispatch(*args, authorize=lambda: True, defer_reconcile=True),
                      DynamicRevisionStatus.ACCEPTED)
        self.reader.assert_not_awaited()
        self.assertEqual(self.ledger.operation_state(*args), "unknown")
        self.assertTrue(self.ledger.delete_accepted(*args, account="42"))
        self.assertFalse(self.ledger.delete_accepted(*args, account="43"))
        self.reader.return_value = {"code": -404}
        self.assertIs(await self.revision.reconcile(*args, authorize=lambda: True), DynamicRevisionStatus.ACCEPTED)
        self.assertIsNone(self.ledger.verified_submission(*args))
        self.reader.return_value = {"http_status": 410, "dynamic_id": "55", "authentication": "anonymous"}
        self.assertIs(await self.revision.reconcile(*args, authorize=lambda: True), DynamicRevisionStatus.SUCCEEDED)
        self.submit.assert_awaited_once()

    async def test_rejects_foreign_original_and_missing_owner_authorization(self):
        self.reader.return_value = detail("original", owner="47")
        with self.assertRaises(ValueError):
            await self.revision.prepare_edit("owner", "operation", "55", "new", authorize=lambda: True)
        with self.assertRaises(PermissionError):
            await self.revision.prepare_edit("owner", "operation", "55", "new", authorize=lambda: False)
        self.assertIsNone(self.ledger.draft("owner", "operation"))
        self.submit.assert_not_awaited()

    def image_detail(self, text, *, url="https://i0.hdslb.com/bfs/new_dyn/original.png", count=1):
        result = detail(text)
        item = result["data"]["item"]
        item["type"] = "DYNAMIC_TYPE_DRAW"
        image = {"src": url, "width": 1, "height": 1}
        item["modules"]["module_dynamic"]["major"] = {"type": "MAJOR_TYPE_DRAW", "draw": {"items": [image] * count}}
        return result

    def setup_image(self):
        from base64 import b64decode

        self.png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2Zt8AAAAASUVORK5CYII=")
        self.reader.return_value = self.image_detail("original")
        self.revision.read_image = AsyncMock(return_value=self.png)

    def approve_image(self, version, digest):
        self.assertFalse(self.ledger.previewed("owner", "operation", version, digest))
        self.assertTrue(self.ledger.previewed("owner", "operation", version, digest, artifact=("pdf", "f" * 64)))
        self.assertTrue(self.ledger.approve("owner", "operation", version, digest, "image-approval", expires=180))

    async def test_image_edit_requires_full_preview_and_matching_readback(self):
        self.setup_image()
        args = await self.revision.prepare_edit("owner", "operation", "55", "next", authorize=lambda: True)
        self.assertEqual(self.ledger.image_asset("owner", "operation", *args), self.png)
        self.approve_image(*args)
        self.assertEqual(await self.revision.dispatch("owner", "operation", *args, authorize=lambda: True), "unknown")
        self.reader.return_value = self.image_detail("next", url="https://i0.hdslb.com/bfs/new_dyn/changed.png")
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "unknown")
        self.reader.return_value = self.image_detail("next")
        self.revision.read_image.return_value = self.png + b"changed fixture"
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "unknown")
        self.revision.read_image.return_value = self.png
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "succeeded")
        self.submit.assert_awaited_once()

    async def test_image_delete_stops_if_original_cdn_bytes_changed(self):
        self.setup_image()
        args = await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        self.approve_image(*args)
        self.revision.read_image.return_value = self.png + b"changed fixture"
        self.assertEqual(await self.revision.dispatch("owner", "operation", *args, authorize=lambda: True), "not_submitted")
        self.submit.assert_not_awaited()

    async def test_image_delete_requires_exact_readback_and_never_reuploads(self):
        self.setup_image()
        args = await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        self.approve_image(*args)
        self.reader.return_value = {"code": -404}
        self.assertEqual(await self.revision.dispatch("owner", "operation", *args, authorize=lambda: True), "unknown")
        self.reader.return_value = {"http_status": 410, "dynamic_id": "55", "authentication": "anonymous"}
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "succeeded")
        self.assertEqual(self.revision.read_image.await_count, 2)
        self.submit.assert_awaited_once()

    async def test_multiple_image_edit_verifies_order_and_all_preview_assets(self):
        from fat_fish.external_platform.image_publication import unpack_images

        self.setup_image()
        original = self.image_detail("original", count=2)
        items = original["data"]["item"]["modules"]["module_dynamic"]["major"]["draw"]["items"]
        items[1] = {**items[1], "src": "https://i0.hdslb.com/bfs/new_dyn/second.png"}
        self.reader.return_value = original
        second = self.png + b"second fixture"
        self.revision.read_image.side_effect = lambda url: second if url.endswith("/second.png") else self.png
        args = await self.revision.prepare_edit("owner", "operation", "55", "next", authorize=lambda: True)
        assets = self.ledger.image_asset("owner", "operation", *args)
        self.assertEqual(unpack_images(assets), (self.png, second))
        self.approve_image(*args)
        self.assertEqual(await self.revision.dispatch("owner", "operation", *args, authorize=lambda: True), "unknown")
        original["data"]["item"]["modules"]["module_dynamic"]["desc"]["text"] = "next"
        items.reverse()
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "unknown")
        items.reverse()
        self.assertEqual(await self.revision.reconcile("owner", "operation", *args, authorize=lambda: True), "succeeded")

    async def test_multiple_image_delete_rechecks_entire_group(self):
        self.setup_image()
        self.reader.return_value = self.image_detail("original", count=3)
        args = await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        self.approve_image(*args)
        self.revision.read_image.side_effect = [self.png, self.png, self.png + b"changed fixture"]
        self.assertEqual(await self.revision.dispatch("owner", "operation", *args, authorize=lambda: True),
                         "not_submitted")
        self.submit.assert_not_awaited()

    async def test_image_groups_above_the_limit_are_rejected(self):
        self.setup_image()
        self.reader.return_value = self.image_detail("original", count=4)
        with self.assertRaises(ValueError):
            await self.revision.prepare_delete("owner", "operation", "55", authorize=lambda: True)
        self.revision.read_image.assert_not_awaited()
