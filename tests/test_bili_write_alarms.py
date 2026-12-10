from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, ProviderId
from fat_fish.core.identity import Role
from fat_fish.external_platform.bili_write_alarms import BiliWriteAlarms, deliver_owner_alarm
from fat_fish.external_platform.publication import PublicationStore


OWNER, BOT = "owner-uuid-fixture", "42"


class BiliWriteAlarmTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "publication.db"
        PublicationStore(self.path)
        self.alarms = BiliWriteAlarms(self.path)

    def test_explicit_receipts_deduplicate_across_restart_and_require_owner(self):
        self.assertFalse(self.alarms.record_platform_signal(OWNER, BOT, http_status="429"))
        self.assertFalse(self.alarms.record_platform_signal(OWNER, BOT, http_status=500))
        self.assertTrue(self.alarms.record_platform_signal(OWNER, BOT, http_status=429))
        restarted = BiliWriteAlarms(self.path)
        self.assertFalse(restarted.record_platform_signal(OWNER, BOT, http_status=429))
        self.assertIsNone(restarted.claim(OWNER, BOT, authorize=lambda: False))
        self.assertIsNone(restarted.claim("other", BOT, authorize=lambda: True))
        alarm = restarted.claim(OWNER, BOT, authorize=lambda: True)
        self.assertEqual(alarm.kind, "rate_limited")
        self.assertIn("限流", alarm.text)
        self.assertIsNone(self.alarms.claim(OWNER, BOT, authorize=lambda: True))
        self.assertEqual(self.alarms.current(OWNER, BOT, authorize=lambda: True), (alarm.text,))
        self.assertFalse(self.alarms.clear_verified_recovery(OWNER, BOT, alarm.kind, verified=lambda: False))
        self.assertTrue(self.alarms.clear_verified_recovery(OWNER, BOT, alarm.kind, verified=lambda: True))
        self.assertTrue(self.alarms.record_platform_signal(OWNER, BOT, verified_challenge=True))
        alarm = self.alarms.claim(OWNER, BOT, authorize=lambda: True)
        self.assertEqual(alarm.kind, "verification_required")

    def test_only_two_distinct_unresolved_outcomes_for_same_account_raise_repeat_alert(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            for operation, account in (("first", BOT), ("second", BOT), ("separate", "43")):
                db.execute("INSERT INTO publication(id, owner, version, body, digest, state) VALUES(?,?,?,?,?,'unknown')",
                           (operation, OWNER, 1, json.dumps({"account": account}), "a" * 64))
        self.assertFalse(self.alarms.record_unresolved(OWNER, BOT, "first", 1))
        self.assertFalse(self.alarms.record_unresolved(OWNER, BOT, "first", 1))
        self.assertFalse(self.alarms.record_unresolved(OWNER, "43", "separate", 1))
        self.assertEqual(self.alarms.current(OWNER, BOT, authorize=lambda: True), ())
        self.assertTrue(self.alarms.record_unresolved(OWNER, BOT, "second", 1))
        self.assertEqual(self.alarms.claim(OWNER, BOT, authorize=lambda: True).kind, "repeat_unresolved")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE publication SET state='succeeded' WHERE id='second'")
        self.assertEqual(self.alarms.current(OWNER, BOT, authorize=lambda: True), ())

    async def test_delivery_requires_owner_and_exact_observed_private_route_with_no_retry(self):
        address = ProviderId("qq", "fixture")
        owner = Account(address, "31")
        room = Conversation(address, "99", ChatKind.PRIVATE, "31", "31")
        other = Conversation(address, "99", ChatKind.PRIVATE, "32", "32")
        slot = SimpleNamespace(enabled=True, provider=SimpleNamespace(
            bot="99", capabilities={Capability.PUSH, Capability.TEXT}, observed_private_rooms=lambda _: (room,),
        ))
        role = [Role.MEMBER]
        runtime = SimpleNamespace(
            connections={address: slot},
            permissions=SimpleNamespace(conversation=lambda *_: SimpleNamespace(role=role[0], principal_id=OWNER)),
            identities=SimpleNamespace(principal_id=lambda _: OWNER),
            send=AsyncMock(side_effect=ConnectionError("synthetic uncertain delivery")),
        )
        self.alarms.record_platform_signal(OWNER, BOT, http_status=412)
        self.assertEqual(await deliver_owner_alarm(self.alarms, runtime, OWNER, BOT, owner, other,
                                                   authorize=lambda: True), "route_unavailable")
        self.assertEqual(await deliver_owner_alarm(self.alarms, runtime, OWNER, BOT, owner, room,
                                                   authorize=lambda: True), "not_claimed")
        runtime.send.assert_not_awaited()
        role[0] = Role.OWNER
        self.assertEqual(await deliver_owner_alarm(self.alarms, runtime, OWNER, BOT, owner, room,
                                                   authorize=lambda: True), "unconfirmed")
        self.assertEqual(await deliver_owner_alarm(self.alarms, runtime, OWNER, BOT, owner, room,
                                                   authorize=lambda: True), "not_claimed")
        runtime.send.assert_awaited_once()
        self.assertEqual(runtime.send.await_args.args[:2], (owner, room))
        self.assertTrue(runtime.send.await_args.kwargs["proactive"])
