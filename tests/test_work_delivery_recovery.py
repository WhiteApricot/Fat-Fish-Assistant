"""Failure injection for reconnect, recovery of delivery and isolation by task."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fat_fish.work.security import Requester
from fat_fish.work.service import WorkService


class WorkRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.settings = {"worker_id": "pc", "token_sha256": "0" * 64}
        self.service = WorkService(self.root, self.settings)
        self.store = self.service.store
        self.link = SimpleNamespace(worker_id="pc", capabilities={"task.query.result"}, send=AsyncMock())
        self.service.transport.link = self.link

    async def asyncTearDown(self):
        self.service.transport.link = None
        await self.service.close()

    def create(self):
        person = Requester("principal", "account", "conversation", "owner")
        return self.store.create(str(uuid4()), person, "pc", "script.run", {}, {})[0]

    async def test_missing_submit_never_runs_twice_and_late_event_is_authoritative(self):
        task = self.create()["id"]
        await self.service.connected(self.link)
        query = self.link.send.await_args.kwargs
        await self.service.receive(self.link, dict(type="task.query.result", task_id=task,
                                                   reply_to=query["message_id"], found=False))
        await self.service.recovery.retry(self.link, delay=0)
        self.assertEqual(["task.query"] * 3, [call.args[0] for call in self.link.send.await_args_list])
        self.assertEqual("outcome_unknown", self.store.get(task)["state"])
        self.assertFalse(self.store.active_for("pc", include_unknown=False))
        self.store.event(task, "pc", 1, "succeeded", {})
        self.assertEqual("succeeded", self.store.get(task)["state"])

    async def test_legacy_peer_and_unrelated_query(self):
        row = self.create()
        self.link.capabilities.clear()
        await self.service.recovery.query(self.link, row)
        self.assertNotIn("report_position", self.link.send.await_args.kwargs)
        await self.service.recovery.retry(self.link, 0)
        self.assertEqual(self.store.get(row["id"])["state"], "outcome_unknown")

    async def test_admission_without_first_event_and_stale_reply(self):
        row = self.create()
        await self.service.recovery.query(self.link, row)
        answer = dict(type="task.query.result", task_id=row["id"], seq=0, state="queued", found=True,
                      reply_to=str(uuid4()))
        await self.service.receive(self.link, answer)
        self.assertEqual("pending_submit", self.store.get(row["id"])["state"])
        answer["reply_to"] = self.link.send.await_args.kwargs["message_id"]
        await self.service.receive(self.link, answer)
        self.assertEqual("submitted", self.store.get(row["id"])["state"])
        self.assertFalse(self.service.recovery.pending)

    async def test_lost_upload_acceptance_reconciles_before_transferring(self):
        person = Requester("p", "a", "c", "owner")
        row, _ = self.store.create("upload", person, "pc", "file.put", {"artifact_id": str(uuid4())}, {})
        self.service.resume_upload = AsyncMock()
        await self.service.connected(self.link)
        self.service.resume_upload.assert_not_awaited()
        await self.service.receive(self.link, dict(type="task.query.result", task_id=row["id"], seq=0,
            state="queued", found=True, reply_to=self.link.send.await_args.kwargs["message_id"]))
        self.service.resume_upload.assert_awaited_once()
        self.assertEqual(self.store.get(row["id"])["state"], "submitted")

    async def test_reopen_after_commit_old_callback_cannot_clear_new_delivery(self):
        task = self.create()["id"]
        self.store.event(task, "pc", 1, "waiting_approval", {})
        approval = self.store.pending_delivery(task)
        self.store.event(task, "pc", 2, "succeeded", {})
        self.store.settle_delivery(approval)
        event = AsyncMock(return_value=None)
        reopened = WorkService(self.root, self.settings, event=event)
        self.assertEqual([task], reopened.store.due_deliveries())
        await reopened._deliver_pending(task)
        event.assert_awaited_once_with(task)
        self.assertFalse(reopened.store.due_deliveries())
        self.store.put_artifact(task, str(uuid4()), {"filename": "output.txt"})
        self.assertEqual([task], reopened.store.due_deliveries())
        await reopened.close()

    async def test_stalled_result_does_not_block_another_and_unknown_is_not_retried(self):
        first, second = self.create()["id"], self.create()["id"]
        for task in (first, second):
            self.store.event(task, "pc", 1, "succeeded", {})
        async with self.service.task_lock(first):
            async with asyncio.timeout(2):
                async with self.service.task_lock(second):
                    self.service.event = AsyncMock(return_value="uncertain")
                    await self.service._deliver_pending(second)
        self.assertEqual([first], self.store.due_deliveries())
        self.assertEqual("uncertain", self.store.pending_delivery(second)["issue"])

    async def test_unknown_platform_acceptance_is_distinct_from_pre_dispatch_failure(self):
        from fat_fish.communication.model import NotSubmitted
        from fat_fish.work.delivery import DeliveryDeferred, send_part

        runtime = SimpleNamespace(send=AsyncMock(side_effect=NotSubmitted()))
        for state, issue in ((None, "retry"), ("unknown", "uncertain"), ("rejected", "failed")):
            runtime.outbound_state = lambda *_: state
            with self.assertRaises(DeliveryDeferred) as error:
                await send_part(runtime, None, None, None, "part")
            self.assertEqual(issue, error.exception.issue)

    async def test_reconnect_drains_more_than_one_page(self):
        with self.store._transaction() as db:
            for i in range(200):
                db.execute("""INSERT INTO tasks VALUES (?,?, 'p','a','c','owner','pc','file.get',
                    '{}','{}',0,?,1,?,NULL,'grant')""",
                           (str(uuid4()), str(i), "running" if i < 130 else "succeeded",
                            '{"artifact":{"artifact_id":"missing"}}'))
        await self.service.connected(self.link)
        self.assertEqual(200, self.link.send.await_count)
        self.assertEqual(200, len({x.kwargs["task_id"] for x in self.link.send.await_args_list}))
