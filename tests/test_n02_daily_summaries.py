import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.text_publication import TextPublication
from fat_fish.memory.runtime import Evidence
from fat_fish.tasks.daily_summaries import DailySummaries
from fat_fish.tasks.executor import ReadExecutor
from fat_fish.tasks.store import TaskStore


class DailySummariesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.now = datetime(2026, 1, 2, 21, tzinfo=timezone.utc).timestamp()
        self.ledger = PublicationStore(self.path / "operations.db", clock=lambda: self.now)
        self.store = TaskStore(self.path / "tasks.db", clock=lambda: self.now)
        self.config = {"account": "42", "room": "fixture", "sender": "owner-account", "starts": "21:00", "stops": "22:30"}
        self.current_bot = "42"
        self.account_allowed = True
        self.active = True
        self.received = []
        self.url = "https://www.bilibili.com/opus/101"
        self.card = Evidence("memory", "公开素材", "reading", "content_read", self.now - 3600, True,
                             "bot-scope", 1, source_ref=self.url, card_id="card", card_version=1,
                             synopsis="介绍如何观察夜空中的星群。")
        self.memory = SimpleNamespace(daily_bot_readings=AsyncMock(return_value=(self.card,)),
                                      daily_readings_active=lambda bot, rows: self.active)
        self.post = AsyncMock(side_effect=self.send)
        self.receipt = AsyncMock(side_effect=self.read_back)
        self.service = TextPublication(self.ledger, self.post, self.receipt, "42")
        self.draft = AsyncMock(return_value="读到区分星群的那段，我想到有时慢一点反而会看见更多。")
        self.worker = DailySummaries(self.store, self.ledger, bot=lambda: self.current_bot, owner=lambda: "owner",
                                     authorize=lambda *_: self.account_allowed, memory=self.memory,
                                     publication=lambda: self.service, draft=self.draft)
        self.executor = ReadExecutor(self.store, self.worker.run)

    def grant(self, scopes=("summary",), quota=1):
        return self.ledger.configure_daily("owner", authorize_owner=lambda: True, scopes=scopes, timezone="UTC",
                                           expires=self.now + 7200, quota=quota, schedule=self.config)

    async def send(self, text, check):
        await asyncio.to_thread(check, "42")
        self.received.append((text, int(self.now)))
        return str(1000 + len(self.received))

    async def read_back(self, ident):
        body, stamp = self.received[int(ident) - 1001]
        return {"code": 0, "data": {"item": {
            "id_str": ident, "type": "DYNAMIC_TYPE_WORD",
            "modules": {"module_author": {"mid": "42", "pub_ts": stamp},
                        "module_dynamic": {"desc": {"text": body}, "major": None}},
        }}}

    async def test_default_off_window_and_unique_dispatch(self):
        self.assertFalse(self.worker.enqueue())
        self.now -= 60
        self.grant()
        self.assertFalse(self.worker.enqueue())
        self.now += 60
        self.assertTrue(self.worker.enqueue())
        self.assertTrue(self.worker.enqueue())
        self.assertTrue(await self.executor.run_once())
        self.assertFalse(await self.executor.run_once())
        self.post.assert_awaited_once()
        self.receipt.assert_awaited_once_with("1001")
        self.assertIn(self.url, self.received[0][0])
        self.draft.assert_awaited_once_with(self.config, "summary",
                                           ({"标题": self.card.text, "概括": self.card.synopsis, "材料": "公开正文"},))
        self.assertEqual(self.received[0][0], self.draft.return_value + "\n\n" + self.url)
        self.assertEqual(self.ledger.unresolved_daily("owner", "42"), None)

    async def test_owner_exact_schedule_uses_the_shared_ledger(self):
        from unittest.mock import patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
        from fat_fish.gateway.platform_gateway import PlatformGateway, Role

        gateway = PlatformGateway(private=self.path)
        owner = SimpleNamespace(principal_id="owner", role=Role.OWNER)
        provider = ProviderId("qq", "fixture")
        sender = Account(provider, "1001")
        room = Conversation(provider, "1002", ChatKind.PRIVATE, sender.subject, sender.subject)
        message = SimpleNamespace(sender=sender, conversation=room)
        runtime = SimpleNamespace(authorize=lambda _: owner)
        policy_file = gateway.path.with_name("ffa-external-operations.db")
        self.ledger = PublicationStore(policy_file, clock=lambda: self.now)
        self.worker.ledger = self.service.ledger = self.ledger
        expiry = datetime.fromtimestamp(self.now + 10800, timezone.utc).isoformat()
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), patch(
                "fat_fish.external_platform.publication.PublicationStore", return_value=self.ledger):
            receipt = gateway._bili_daily_policy(runtime, message, "owner", ("at", "UTC", "21:03", expiry, "highlight"))
        self.assertIn("21:03", receipt)
        self.assertFalse(self.worker.enqueue())
        self.now += 180
        self.assertTrue(self.worker.enqueue())
        self.assertTrue(await self.executor.run_once())
        self.assertIn("慢一点", self.received[0][0])
        self.assertEqual(self.draft.await_args.args[1], "highlight")
        self.assertTrue(self.worker.enqueue())
        self.assertFalse(await self.executor.run_once())
        self.post.assert_awaited_once()
        self.now += 301
        self.assertFalse(self.worker.enqueue())

    async def test_empty_or_revoked_evidence_does_not_publish(self):
        self.grant()
        self.memory.daily_bot_readings.return_value = ()
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        self.post.assert_not_awaited()
        self.now += 120
        self.memory.daily_bot_readings.return_value = (self.card,)
        self.active = False
        self.assertTrue(await self.executor.run_once())
        self.post.assert_not_awaited()

    async def test_missing_reflection_or_unapproved_link_does_not_publish(self):
        self.grant()
        self.draft.return_value = None
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        self.now += 120
        self.draft.return_value = "感想 https://example.org"
        self.assertTrue(await self.executor.run_once())
        self.post.assert_not_awaited()
        self.assertIsNone(self.ledger.unresolved_daily("owner", "42"))

    async def test_midway_revocation_prevents_network_submit(self):
        async def stopped(_, check):
            self.account_allowed = False
            with self.assertRaises(PermissionError):
                await asyncio.to_thread(check, "42")
            raise NotSubmitted("revoked")

        self.grant()
        self.worker.enqueue()
        self.post.side_effect = stopped
        self.assertTrue(await self.executor.run_once())
        self.receipt.assert_not_awaited()
        self.assertFalse(self.received)

    async def test_confirmed_csrf_rejection_pauses_the_daily_schedule(self):
        from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected

        async def rejected(_, check):
            await asyncio.to_thread(check, "42")
            raise DynamicCsrfRejected

        self.grant(quota=2)
        self.post.side_effect = rejected
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        self.assertIsNone(self.ledger.unresolved_daily("owner", "42"))
        self.now += 120
        self.grant(scopes=("summary", "highlight"), quota=2)
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        self.post.assert_awaited_once()
        self.receipt.assert_not_awaited()

    async def test_unknown_receipt_only_rechecks_and_respects_persisted_budget(self):
        self.receipt.side_effect = None
        self.receipt.return_value = {"code": -1}
        self.grant()
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        pending = self.ledger.unresolved_daily("owner", "42")
        self.assertEqual(pending["receipt"], "1001")
        for delay in (90, 90, 180):
            self.now += delay
            # Each scheduler attempt re-opens the same durable publication database.
            self.worker.ledger = PublicationStore(self.path / "operations.db", clock=lambda: self.now)
            self.assertTrue(await self.executor.run_once())
        self.post.assert_awaited_once()
        self.assertEqual(self.receipt.await_count, 4)
        self.assertIsNone(self.ledger.reserve_daily_recheck(pending["id"]))

    async def test_owner_can_reconcile_daily_after_policy_revoked_without_operation_id(self):
        from unittest.mock import patch
        from fat_fish.communication.model import ChatKind
        from fat_fish.gateway.platform_gateway import PlatformGateway, Role

        self.ledger = PublicationStore(self.path / "ffa-external-operations.db", clock=lambda: self.now)
        self.worker.ledger = self.service.ledger = self.ledger
        self.receipt.side_effect = None
        self.receipt.return_value = {}
        self.grant()
        self.worker.enqueue()
        self.assertTrue(await self.executor.run_once())
        pending = self.ledger.unresolved_daily("owner", "42")
        self.ledger.configure_daily("owner", authorize_owner=lambda: True)
        command = AsyncMock(return_value="核验")
        gateway = SimpleNamespace(path=self.path / "settings.json", _bili_publication_command=command)
        admission = SimpleNamespace(principal_id="owner", role=Role.OWNER)
        runtime = SimpleNamespace(authorize=lambda message: admission)
        msg = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
        words = ("/bili", "policy", "reconcile")
        event = object()
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            self.assertEqual(await PlatformGateway._bili_command(gateway, runtime, msg, admission, words, event),
                             "核验")
            command.assert_awaited_once_with(
                runtime, msg, admission, ("reconcile", pending["id"], str(pending["version"]), pending["digest"]), event)
            runtime.authorize = lambda message: SimpleNamespace(principal_id="another", role=Role.OWNER)
            response = await PlatformGateway._bili_command(gateway, runtime, msg, admission, words, event)
            self.assertIn("只有主人", response)
            self.assertEqual(command.await_count, 1)
        self.post.assert_awaited_once()

    async def test_rebound_bot_does_not_inherit_daily_authority(self):
        self.grant()
        self.worker.enqueue()
        self.current_bot = "77"
        self.assertTrue(await self.executor.run_once())
        self.assertFalse(self.worker.enqueue())
        self.post.assert_not_awaited()
