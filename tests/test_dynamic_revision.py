"""Tests for the independent edit approval, reservation, and readback."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from fat_fish.external_platform.dynamic_revision import DynamicRevision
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
                         "not_claimed")
        self.reader.return_value = {"http_status": 410, "dynamic_id": "77", "authentication": "anonymous"}
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "unknown")
        self.reader.return_value["dynamic_id"] = "55"
        self.assertEqual(await self.revision.reconcile(*args, authorize=lambda: True), "succeeded")
        self.submit.assert_awaited_once()

    async def test_rejects_foreign_original_and_missing_owner_authorization(self):
        self.reader.return_value = detail("original", owner="47")
        with self.assertRaises(ValueError):
            await self.revision.prepare_edit("owner", "operation", "55", "new", authorize=lambda: True)
        with self.assertRaises(PermissionError):
            await self.revision.prepare_edit("owner", "operation", "55", "new", authorize=lambda: False)
        self.assertIsNone(self.ledger.draft("owner", "operation"))
        self.submit.assert_not_awaited()
