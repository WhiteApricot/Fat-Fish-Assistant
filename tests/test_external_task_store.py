import tempfile
import unittest
from pathlib import Path

from fat_fish.communication.model import key
from fat_fish.tasks.store import TaskStore


class TaskStoreTests(unittest.TestCase):
    def test_exploration_excludes_scoped_reads_and_only_active_or_successful_reservations(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tasks.db"
            store = TaskStore(path, clock=lambda: 1)
            target = "https://www.bilibili.com/video/BV11TCgz8EFb"
            dynamic = "https://www.bilibili.com/opus/1278682442032480294"
            chat_video = "https://www.bilibili.com/video/BV1BBpozAEDB"
            regular = {"target": dynamic, "principal": "owner", "platform_account": key("bilibili", "42")}
            store.submit("private", "ordinary-read", regular, priority=2, expires=90)
            self.assertTrue(store.finish(store.claim(5), state="succeeded", document={
                "status": "partial", "source": {"url": dynamic},
            }))
            store.remember_exploration_read("42", "owner", chat_video)
            store = TaskStore(path, clock=lambda: 1)
            self.assertEqual(store.exploration_seen_sources("42", "owner", (target, dynamic, chat_video)),
                             {chat_video})
            self.assertFalse(store.exploration_source_seen("43", "owner", dynamic))
            self.assertFalse(store.exploration_source_seen("42", "other", dynamic))

            plan = {"exploration": {"bot": "42"}}
            first = store.submit("owner", "first", plan, priority=2, expires=90)
            first_lease = store.claim(5)
            self.assertTrue(store.reserve_exploration_source("42", target, first, principal="owner"))
            self.assertFalse(store.exploration_source_seen("42", "owner", target, task=first))
            self.assertTrue(store.exploration_source_seen("42", "owner", target))
            self.assertTrue(store.finish(first_lease, state="succeeded", document={"status": "skipped"}))
            self.assertFalse(store.exploration_source_seen("42", "owner", target))

            second = store.submit("owner", "second", plan, priority=2, expires=90)
            self.assertTrue(store.reserve_exploration_source("42", target, second, principal="owner"))
            self.assertTrue(store.finish(store.claim(5), state="succeeded", document={
                "status": "partial", "source": {"url": target},
            }))
            self.assertFalse(store.exploration_source_seen("42", "other", target))

    def test_partial_subtitle_progress_can_be_retried_only_in_its_original_scope(self):
        with tempfile.TemporaryDirectory() as root:
            clock = [100]
            store = TaskStore(Path(root) / "tasks.db", clock=lambda: clock[0])
            target = "https://www.bilibili.com/video/BV11TCgz8EFb"
            seed = {"principal": "owner", "exploration": {"bot": "42"}}
            first = store.submit("original", "one", seed, priority=2, expires=400)
            lease = store.claim(5)
            self.assertTrue(store.reserve_exploration_source("42", target, first, principal="owner"))
            progress = {"signature": {"aid": "4"}, "collected": [
                {"number": 1, "cid": "5", "state": "complete", "authentication": "anonymous", "text": "P1"},
            ]}
            self.assertTrue(store.finish(lease, state="succeeded", document={
                "status": "partial", "source": {"url": target}, "subtitle_resume": progress,
            }))
            self.assertNotIn("subtitle_resume", store.status("original", first)["result"])
            self.assertFalse(store.exploration_source_seen("42", "owner", target))
            resumed = store.submit("original", "two", seed, priority=2, expires=400)
            other = store.submit("different", "three", seed, priority=2, expires=400)
            self.assertEqual(store.resumable_exploration_parts(resumed, "42", target), progress)
            self.assertEqual(store.resumable_exploration_parts(other, "42", target), {})
            self.assertEqual(store.resumable_exploration_parts(resumed, "24", target), {})
            clock[0] += 1801
            self.assertEqual(store.resumable_exploration_parts(resumed, "42", target), {})

    def test_exploration_batch_reuses_durable_children_and_cancels_with_parent(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tasks.db"
            store = TaskStore(path, clock=lambda: 1)
            plan = {"bot": "42", "videos_per_run": 3}
            batch = store.submit("owner", "batch", {"exploration": plan}, priority=2, expires=90)
            lease = store.claim(5)
            candidates = [("https://www.bilibili.com/video/BV11TCgz8EFb", False),
                          ("https://www.bilibili.com/video/BV1i24P6rEmt", True)]
            self.assertTrue(store.submit_exploration_items(lease, candidates))
            reopened = TaskStore(path, clock=lambda: 1)
            self.assertTrue(reopened.submit_exploration_items(lease, candidates))
            self.assertEqual([state for state, _ in reopened.exploration_item_results(batch)], ["queued", "queued"])
            self.assertTrue(reopened.cancel("owner", batch))
            self.assertFalse(reopened.submit_exploration_items(lease, candidates))
            self.assertEqual([state for state, _ in reopened.exploration_item_results(batch)], ["cancelled", "cancelled"])

    def test_exploration_schedule_counts_rounds_independently_of_results_and_manual_runs(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "tasks.db", clock=lambda: 1)
            day = "2026-12-10"
            bot = "42"
            revision = store.save_plan(bot, {"quota": 2, "videos_per_run": 3}, authorize=lambda: True)
            seed = {"exploration": {"bot": bot, "schedule": revision}}
            complete = {"status": "complete", "authentication": "anonymous", "reading_mode": "public_subtitles",
                        "summary": {"status": "generated"}}

            manual = store.submit("owner", "manual", {"exploration": {"bot": bot, "deliver_on_complete": True}},
                                  priority=3, expires=90)
            lease = store.claim(5)
            self.assertEqual(lease.task_id, manual)
            self.assertTrue(store.finish(lease, state="succeeded", document=complete))

            def admit(slot):
                return store.admit_exploration_day(bot, revision, day, "owner", seed, 90, slot=slot)

            self.assertTrue(admit(0))
            self.assertFalse(admit(0))
            self.assertTrue(store.finish(store.claim(5), state="succeeded", document={"status": "partial"}))
            self.assertTrue(admit(1))
            self.assertTrue(store.finish(store.claim(5), state="failed", document={"status": "unavailable"}))
            self.assertFalse(admit(2))
            revision = store.save_plan(bot, {"quota": 2, "videos_per_run": 1}, authorize=lambda: True)
            self.assertFalse(admit(0))
            self.assertFalse(admit(1))
            self.assertTrue(store.admit_exploration_day(bot, revision, "2026-12-11", "owner", seed, 90))

    def test_exploration_lanes_have_independent_same_day_reservations_and_switches(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "queue.sqlite3"
            store = TaskStore(path, clock=lambda: 1)
            authorize = lambda: True
            bot, day = "42", "2026-12-10"
            assistant_plan = {"quota": 1, "videos_per_run": 3}
            owner_plan = {"quota": 2, "videos_per_run": 5}
            assistant = store.save_plan(bot, assistant_plan, authorize=authorize)
            owner = store.save_plan(bot, owner_plan, authorize=authorize, kind="owner")
            self.assertTrue(store.admit_exploration_day(bot, assistant, day, "scope", {}, 90))
            self.assertTrue(store.admit_exploration_day(bot, owner, day, "scope", {}, 90, kind="owner"))
            store.save_plan(bot, None, authorize=authorize)
            store = TaskStore(path, clock=lambda: 1)
            self.assertEqual(store.plan(bot)["config"], assistant_plan)
            self.assertFalse(store.plan(bot)["enabled"])
            self.assertEqual(store.plan(bot, kind="owner")["config"], owner_plan)
            self.assertTrue(store.admit_exploration_day(bot, owner, day, "scope", {}, 90, slot=1, kind="owner"))
            self.assertFalse(store.admit_exploration_day(bot, owner, day, "scope", {}, 90, slot=0, kind="owner"))

    def test_exploration_legacy_plan_retains_its_existing_slot_count(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "tasks.db", clock=lambda: 1)
            revision = store.save_plan("42", {"quota": 2}, authorize=lambda: True)
            self.assertEqual(store.plan("42")["config"], {"quota": 2, "videos_per_run": 3})
            self.assertFalse(store.admit_exploration_day("42", revision, "2026-12-10", "owner", {}, 90, slot=2))
            revision = store.save_plan("42", {"quota": 1, "attempt_quota": 4}, authorize=lambda: True)
            self.assertEqual(store.plan("42")["config"], {"quota": 4, "videos_per_run": 3})
            self.assertTrue(store.admit_exploration_day("42", revision, "2026-12-10", "owner", {}, 90, slot=3))
            store.save_plan("43", {}, authorize=lambda: True)
            self.assertEqual(store.plan("43")["config"], {"quota": 1, "videos_per_run": 3})

    def test_feed_excludes_only_the_current_bots_completed_public_video_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            store = TaskStore(Path(folder) / "queue.db")
            cases = (("42", "BV1234567890", "complete", "anonymous"),
                     ("42", "BV0987654321", "partial", "anonymous"),
                     ("43", "BV2222222222", "complete", "anonymous"),
                     ("42", "BV3333333333", "complete", "verified_bot"))
            for bot, native_id, status, authentication in cases:
                store.submit("fixture", native_id, {"exploration": {"bot": bot}}, priority=3,
                             expires=store.clock() + 60)
                lease = store.claim(30)
                self.assertTrue(store.finish(lease, state="succeeded", document={
                    "source": {"kind": "video", "native_id": native_id},
                    "status": status, "authentication": authentication,
                }))
            self.assertEqual(store.completed_exploration_videos("42"), ("BV1234567890",))

    def test_single_slot_and_token_fencing_after_expiry(self):
        with tempfile.TemporaryDirectory() as root:
            now = [10]
            path = Path(root) / "queue.db"
            store = TaskStore(path, clock=lambda: now[0])
            task_id = store.submit("bili", "sample", {"id": "1"}, priority=2, expires=100)
            self.assertEqual(store.submit("bili", "sample", {"id": "1"}, priority=2, expires=100), task_id)
            first = store.claim(1)
            now[0] = 12
            restarted = TaskStore(path, clock=lambda: now[0])
            self.assertIsNone(restarted.claim(5))
            self.assertFalse(store.finish(first, state="succeeded", document={}))
            self.assertTrue(restarted.recover(first))
            second = restarted.claim(5)
            self.assertNotEqual(second.token, first.token)
            self.assertFalse(store.recover(first))
            self.assertTrue(restarted.finish(second, state="succeeded", document={"ok": True}))

    def test_readiness_claim_is_reserved_and_uses_the_same_slot(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 10)
            ordinary = store.submit("owner", "read", {"runtime_readiness": True}, priority=1, expires=200)
            store.schedule_readiness()
            read = store.claim(50)
            self.assertEqual(read.task_id, ordinary)
            self.assertFalse(read.runtime_readiness)
            self.assertEqual(read.deadline, 60)
            self.assertIsNone(store.claim(50, readiness_seconds=80))
            self.assertTrue(store.finish(read, state="queued", document={}))
            readiness = store.claim(50, readiness_seconds=80)
            self.assertTrue(readiness.runtime_readiness)
            self.assertEqual(readiness.deadline, 90)
            self.assertIsNone(store.claim(50))
            self.assertFalse(store.cancel("owner", readiness.task_id))
            self.assertTrue(store.finish(readiness, state="succeeded", document={}))
            self.assertEqual(store.claim(50, readiness_seconds=80).task_id, ordinary)

    def test_windows_budget_is_reserved_only_for_dsh_work_and_keeps_single_slot(self):
        from fat_fish.external_platform.dsh_wsl import DshWslTiming
        from fat_fish.tasks.executor import ReadExecutor
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 10)
            timing = DshWslTiming(115, 18)
            runtime = ReadExecutor(store, None, timeout=45, readiness_timeout=timing.readiness,
                                   wsl_timing=timing, needs_dsh=OwnerReadTasks._slice_uses_dsh)
            store.schedule_readiness()
            budget = timing.readiness + timing.cleanup_reserve
            readiness = store.claim(50, readiness_seconds=budget)
            self.assertEqual(readiness.deadline, 188)
            self.assertTrue(store.finish(readiness, state="succeeded", document={}))
            task = store.submit("owner", "read", {}, priority=1, expires=500)
            ordinary = store.claim(50, select_lease_seconds=runtime._lease_seconds)
            self.assertEqual(ordinary.deadline, 60)
            checkpoint = {"summary_evidence": {"status": "complete"}}
            self.assertTrue(store.finish(ordinary, state="queued", document=checkpoint))
            slow = store.claim(50, select_lease_seconds=runtime._lease_seconds)
            self.assertEqual(slow.task_id, task)
            self.assertEqual(slow.deadline, 211)
            self.assertIsNone(store.claim(50))
            self.assertTrue(store.finish(slow, state="succeeded", document={}))
            plan = {"exploration": {"revision": 1}}
            self.assertEqual(runtime._lease_seconds(plan, {"engagement_evidence": {}}), 201)
            self.assertEqual(runtime._lease_seconds(plan, {"engagement_evidence": {},
                                                           "engagement_proposal": {"action": "comment"}}), 50)
            self.assertEqual(runtime._lease_seconds({"reply_auto_revision": 1}, {"proof": {}}), 201)
            self.assertEqual(runtime._lease_seconds({"reply_auto_revision": 1},
                                                    {"proof": {}, "proposal": "reply"}), 50)
            with self.assertRaises(ValueError):
                store.claim(50, readiness_seconds=181)

    def test_windows_media_uses_its_own_bounded_lease_without_requiring_a_dsh_summarizer(self):
        from unittest.mock import patch
        from fat_fish.external_platform import bili_media_windows
        from fat_fish.tasks.executor import ReadExecutor

        with tempfile.TemporaryDirectory() as root, \
                patch.object(bili_media_windows.sys, "platform", "win32"), \
                patch.object(bili_media_windows, "configuration", return_value=(Path("ffmpeg.exe"), "a" * 64)):
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 10)
            runtime = ReadExecutor(store, None, timeout=45, media_budget=bili_media_windows.read_task_budget)
            for kind, slice_seconds, lease_seconds in (
                ("frames", 55, 60), ("audio_sample", 55, 60),
                ("audio_transcription", 70, 75), ("vision_analysis", 70, 75),
                ("related", 45, 50),
            ):
                with self.subTest(kind=kind):
                    payload = {kind: {}}
                    task = store.submit("owner", kind, payload, priority=1, expires=500)
                    lease = store.claim(50, select_lease_seconds=runtime._lease_seconds)
                    self.assertEqual(lease.task_id, task)
                    self.assertEqual(runtime._slice_seconds(payload, None), slice_seconds)
                    self.assertEqual(lease.deadline, 10 + lease_seconds)
                    self.assertIsNone(store.claim(50))
                    self.assertTrue(store.finish(lease, state="succeeded", document={}))

    def test_priority_checkpoint_and_namespaced_cancel(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 10)
            background = store.submit("bili", "bg", {}, priority=3, expires=100)
            foreground = store.submit("bili", "fg", {}, priority=1, expires=100)
            self.assertFalse(store.cancel("another", background))
            lease = store.claim(2)
            self.assertEqual(lease.task_id, foreground)
            self.assertTrue(store.finish(lease, state="queued", document={"offset": 5}))
            self.assertEqual(store.claim(2).checkpoint, {"offset": 5})
            self.assertTrue(store.cancel("bili", background))




    def test_terminal_and_expired_tasks_discard_intermediate_evidence(self):
        from contextlib import closing
        import sqlite3

        with tempfile.TemporaryDirectory() as root:
            now = [10]
            path = Path(root) / "queue.db"
            store = TaskStore(path, clock=lambda: now[0])
            for key in ("complete", "failed", "queued-expiry", "leased-expiry"):
                ident = store.submit("owner", key, {}, priority=1, expires=now[0] + 20)
                lease = store.claim(5)
                self.assertTrue(store.finish(lease, state="queued", document={"intermediate": "fixture"}))
                if key == "queued-expiry":
                    now[0] += 21
                    self.assertIsNone(store.claim(5))
                else:
                    lease = store.claim(5)
                    self.assertEqual(lease.checkpoint, {"intermediate": "fixture"})
                    if key == "leased-expiry":
                        now[0] += 21
                        self.assertTrue(store.recover(lease))
                    else:
                        state = "failed" if key == "failed" else "succeeded"
                        self.assertTrue(store.finish(lease, state=state, document={"verified": True}))
                with closing(sqlite3.connect(path)) as db:
                    saved, = db.execute("SELECT checkpoint FROM external_read_task WHERE id=?", (ident,)).fetchone()
                self.assertIsNone(saved)

    def test_watch_candidate_reservation_survives_restart_and_is_bound_to_lease(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "watch.db"
            store = TaskStore(path, clock=lambda: 10)
            store.submit("owner", "first", {}, priority=3, expires=100)
            first = store.claim(5)
            self.assertTrue(store.remember_watch_candidate(first, "42", "target", "notify"))
            self.assertTrue(store.finish(first, state="queued", document={"phase": 2}))
            restarted = TaskStore(path, clock=lambda: 10)
            next_slice = restarted.claim(5)
            self.assertFalse(restarted.remember_watch_candidate(first, "42", "target", "notify"))
            self.assertTrue(restarted.remember_watch_candidate(next_slice, "42", "target", "notify"))
            self.assertTrue(restarted.finish(next_slice, state="succeeded", document={}))
            restarted.submit("owner", "another-task", {}, priority=3, expires=100)
            another = restarted.claim(5)
            self.assertFalse(restarted.remember_watch_candidate(another, "42", "target", "notify"))
            self.assertTrue(restarted.remember_watch_candidate(another, "42", "another_target", "notify"))

    def test_external_media_upload_claim_is_fenced_and_survives_expired_execution(self):
        for purpose, other in (("audio_transcription", "vision_analysis"), ("vision_analysis", "audio_transcription")):
            with tempfile.TemporaryDirectory() as root:
                now = [10]
                path = Path(root) / "queue.db"
                store = TaskStore(path, clock=lambda: now[0])
                ordinary = store.submit("owner", "not-audio", {}, priority=1, expires=100)
                lease = store.claim(5)
                self.assertEqual(lease.task_id, ordinary)
                self.assertFalse(store.claim_media_dispatch(lease, purpose))
                self.assertTrue(store.finish(lease, state="succeeded", document={}))
                job = store.submit("owner", "speech", {purpose: {"cid": "99"}}, priority=1, expires=100)
                lease = store.claim(5)
                self.assertEqual(lease.task_id, job)
                self.assertFalse(store.claim_media_dispatch(lease, other))
                self.assertTrue(store.claim_media_dispatch(lease, purpose))
                self.assertFalse(store.claim_media_dispatch(lease, purpose))
                now[0] = 20
                reopened = TaskStore(path, clock=lambda: now[0])
                self.assertTrue(reopened.recover(lease))
                self.assertFalse(reopened.claim_media_dispatch(reopened.claim(5), purpose))

    def test_in_flight_cancel_holds_slot_and_discards_late_artifact(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db", clock=lambda: 10)
            task = store.submit("owner", "one", {}, priority=1, expires=100)
            other = store.submit("owner", "two", {}, priority=2, expires=100)
            lease = store.claim(10)
            self.assertFalse(store.cancel("other", task))
            self.assertTrue(store.cancel("owner", task))
            self.assertEqual(store.status("owner", task)["state"], "cancelling")
            self.assertIsNone(store.claim(10))
            self.assertTrue(store.finish(lease, state="succeeded", document={"must_not_escape": 1}))
            self.assertEqual(store.status("owner", task), {"state": "cancelled", "result": None})
            self.assertEqual(store.claim(10).task_id, other)


class ReadExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_reply_failure_retains_only_stage_and_error_type(self):
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice

        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks.db")
            task = store.submit("scope", "event", {"account_reply": 1}, priority=2,
                                expires=store.clock() + 120)

            async def handle(lease):
                if not lease.checkpoint:
                    return ReadSlice({"notices": ["comment material"], "reply_proof": {"text": "sample"},
                                      "reply_context": {"coverage": "public_comment_sample"}}, resume_after=0)
                raise RuntimeError("details must not be logged or retained")

            executor = ReadExecutor(store, handle)
            self.assertTrue(await executor.run_once())
            with self.assertLogs("fat_fish.tasks.executor", "WARNING") as log:
                self.assertTrue(await executor.run_once())
            self.assertEqual(store.status("scope", task), {"state": "failed", "result": {
                "reason": "read_failed", "stage": "reply_draft", "error_type": "RuntimeError",
            }})
            self.assertIn("stage=reply_draft, type=RuntimeError", log.output[0])
            self.assertNotIn("details must not", log.output[0])

    async def test_scheduler_cancels_readiness_and_holds_slot_until_cleanup(self):
        import asyncio
        from fat_fish.tasks.executor import ReadExecutor
        from fat_fish.tasks.scheduler import ReadScheduler

        began, cleaning, release = (asyncio.Event() for _ in range(3))
        budgets = []

        async def prepare(budget):
            budgets.append(budget)
            began.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

        async def handle(lease):
            self.fail("An external task ran during readiness or shutdown")

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            task = store.submit("owner", "read", {}, priority=1, expires=store.clock() + 120)
            scheduler = ReadScheduler(ReadExecutor(store, handle, timeout=45, prepare_runtime=prepare))
            scheduler.start()
            await asyncio.wait_for(began.wait(), 3)
            closing = asyncio.create_task(scheduler.close())
            try:
                await asyncio.wait_for(cleaning.wait(), 3)
                self.assertIsNone(await asyncio.to_thread(store.claim, 50))
                self.assertEqual(budgets, [75])
                self.assertEqual((await asyncio.to_thread(store.status, "owner", task))["state"], "queued")
            finally:
                release.set()
                await asyncio.wait_for(closing, 3)
            self.assertEqual((await asyncio.to_thread(store.claim, 50)).task_id, task)

    async def test_readiness_failure_keeps_platform_reads_available(self):
        import asyncio
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice
        from fat_fish.tasks.scheduler import ReadScheduler

        finished = asyncio.Event()
        calls = []

        async def prepare(_):
            calls.append("readiness")
            raise TimeoutError("synthetic readiness failure")

        async def handle(lease):
            calls.append("read")
            finished.set()
            return ReadSlice({"result": "from provider"})

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            task = store.submit("owner", "read", {}, priority=1, expires=store.clock() + 120)
            scheduler = ReadScheduler(ReadExecutor(store, handle, timeout=45, prepare_runtime=prepare))
            scheduler.start()
            try:
                await asyncio.wait_for(finished.wait(), 3)
            finally:
                await asyncio.wait_for(scheduler.close(), 3)
            self.assertEqual(calls, ["readiness", "read"])
            self.assertEqual(store.status("owner", task)["state"], "succeeded")



    async def test_windows_crash_reclaims_only_after_the_named_job_drains(self):
        import asyncio
        import json
        import os
        import subprocess
        import sys
        from fat_fish.external_platform.process_fence import worker_identity
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice

        if os.name != "nt" or worker_identity() is None:
            self.skipTest("Windows process identity required")
        import psutil

        script = r'''import asyncio, json, os, subprocess, sys
from pathlib import Path
from fat_fish.external_platform.dsh_stdio import DshStdio
from fat_fish.external_platform.process_fence import track_processes, worker_identity
from fat_fish.tasks.store import TaskStore

async def hold():
    root = Path(sys.argv[1])
    store = TaskStore(root / "tasks.db", clock=lambda: 10)
    lease = store.claim(2, worker=worker_identity())
    fixture = """
import json, os, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
request = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                  "result": {"pid": os.getpid(), "child": child.pid}}), flush=True)
sys.stdin.read()
"""
    with track_processes(lambda kind, name: store.record_guard(lease, kind, name)):
        async with DshStdio([sys.executable, "-c", fixture], cwd=root, env=os.environ) as test:
            print(json.dumps(await test.call("fixture")), flush=True)
            await asyncio.to_thread(sys.stdin.buffer.read, 1)
            os._exit(0)

asyncio.run(hold())
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = [10]
            store = TaskStore(root / "tasks.db", clock=lambda: now[0])
            ident = store.submit("fixture", "job", {}, priority=2, expires=100)
            original = store.claim(10)
            self.assertTrue(store.finish(original, state="queued", document={"previous_slice": True}))
            holder = subprocess.Popen([sys.executable, "-c", script, tmp], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            recovered = []

            async def handler(lease):
                recovered.append(lease.checkpoint)
                return ReadSlice({"ok": True})

            executor = ReadExecutor(store, handler)
            try:
                output = await asyncio.wait_for(asyncio.to_thread(holder.stdout.readline), 8)
                if not output:
                    self.fail(holder.stderr.read())
                processes = json.loads(output)
                now[0] = 13
                execution = store.expired_execution()
                self.assertEqual(execution[0].task_id, ident)
                self.assertEqual(execution[2][0][0], "windows_job")
                self.assertFalse(await executor.run_once())
                holder.communicate("x", timeout=10)
                self.assertEqual(holder.returncode, 0)
                self.assertTrue(await executor.run_once())
                self.assertEqual(recovered, [{"previous_slice": True}])
                self.assertEqual(store.status("fixture", ident)["state"], "succeeded")
                self.assertIsNone(store.expired_execution())
                for pid in processes.values():
                    self.assertFalse(psutil.pid_exists(pid))
            finally:
                if holder.poll() is None:
                    holder.kill()
                holder.communicate(timeout=10)

    async def test_unknown_or_uncontained_execution_stays_fenced(self):
        from unittest.mock import patch
        from fat_fish.external_platform.process_fence import prior_stopped

        previous = {"platform": "linux", "machine": "fixture", "boot": "first", "namespace": ["one", "two"],
                    "pid": 200, "started": 5}
        current = {**previous, "pid": 201}
        with patch("fat_fish.external_platform.process_fence._linux_start", return_value=10) as inspect:
            self.assertFalse(prior_stopped(previous, [("uncontained", "linux_process_group")], current))
            inspect.return_value = 5
            self.assertFalse(prior_stopped(previous, [], current))
        self.assertFalse(prior_stopped(previous, (), {**current, "namespace": ["different"]}))
        self.assertFalse(prior_stopped(previous, (), {**current, "machine": "different"}))
        self.assertTrue(prior_stopped(previous, [("uncontained", "linux_process_group")], {**current, "boot": "second"}))
    async def test_timeout_waits_for_cleanup_before_releasing_slot(self):
        import asyncio
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            expires = store.clock() + 60
            first = store.submit("fixture", "slow", {}, priority=1, expires=expires)
            second = store.submit("fixture", "next", {}, priority=2, expires=expires)
            cleaning = asyncio.Event()
            stopped = asyncio.Event()

            async def handler(lease):
                if lease.task_id != first:
                    return ReadSlice({"ok": True})
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await stopped.wait()

            executor = ReadExecutor(store, handler, timeout=.02)
            run = asyncio.create_task(executor.run_once())
            await asyncio.wait_for(cleaning.wait(), 2)
            self.assertFalse(await executor.run_once())
            stopped.set()
            self.assertTrue(await run)
            self.assertTrue(await executor.run_once())
            with store.transaction() as db:
                states = dict(db.execute("SELECT id, state FROM external_read_task"))
            self.assertEqual(states, {first: "failed", second: "succeeded"})

    async def test_unconfirmed_cleanup_keeps_slot_fenced_even_on_cancel(self):
        import asyncio
        from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
        from fat_fish.tasks.executor import ReadExecutor

        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "queue.db"
                store = TaskStore(path)
                expires = store.clock() + 60
                first = store.submit("scope", "first", {}, priority=1, expires=expires)
                store.submit("scope", "next", {}, priority=2, expires=expires)
                started = asyncio.Event()

                async def handler(_):
                    try:
                        started.set()
                        await asyncio.Event().wait()
                    finally:
                        raise ProcessCleanupUnconfirmed("fixture")

                runner = asyncio.create_task(ReadExecutor(store, handler, timeout=1 if cancel else .02).run_once())
                await asyncio.wait_for(started.wait(), 2)
                if cancel:
                    self.assertTrue(store.cancel("scope", first))
                with self.assertRaises(ProcessCleanupUnconfirmed):
                    await runner
                after_restart = TaskStore(path)
                self.assertIsNone(after_restart.claim(5))
                self.assertEqual(after_restart.status("scope", first), {
                    "state": "cancelling" if cancel else "leased", "result": None,
                })

    async def test_checkpoint_is_reused_after_a_slice(self):
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            store.submit("fixture", "sliced", {}, priority=1, expires=store.clock() + 60)
            seen = []

            async def handler(lease):
                seen.append(lease.checkpoint)
                if lease.checkpoint is None:
                    return ReadSlice({"offset": 1}, resume_after=0)
                return ReadSlice({"finished": True})

            executor = ReadExecutor(store, handler)
            self.assertTrue(await executor.run_once())
            self.assertTrue(await executor.run_once())
            self.assertEqual(seen, [None, {"offset": 1}])



class ReadSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_registers_after_recovering_the_previous_expired_readiness(self):
        import asyncio
        from unittest.mock import patch
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice
        from fat_fish.tasks.scheduler import ReadScheduler

        with tempfile.TemporaryDirectory() as root:
            now = [10.0]
            store = TaskStore(Path(root) / "queue.db", clock=lambda: now[0])
            original = store.schedule_readiness()
            previous = {"platform": "windows", "machine": "fixture", "pid": 40, "started": 7}
            lease = store.claim(75, worker=previous, readiness_seconds=80)
            guard = ("wsl_dsh", '["Ubuntu", "ffa-dsh-fixture"]')
            store.record_guard(lease, *guard)
            now[0] += 185
            registrations = []
            attempts = []
            settled = asyncio.Event()
            original_schedule = store.schedule_readiness
            original_retry = store.retry_readiness
            provider = store.submit("owner", "waiting", {}, priority=1, expires=now[0] + 60)

            def schedule():
                generation = original_schedule()
                registrations.append(generation)
                return generation

            def retry(generation, *, delay):
                result = original_retry(generation, delay=delay)
                now[0] += delay + 1
                return result

            def stopped(owner, guards, current):
                self.assertEqual(owner, previous)
                self.assertEqual(tuple(map(tuple, guards)), (guard,))
                self.assertEqual(current["pid"], 41)
                return True

            async def prepare(_):
                attempts.append("readiness")
                if len(attempts) == 2:
                    settled.set()
                    return True
                return False

            async def handle(task):
                self.assertEqual(task.task_id, provider)
                attempts.append("provider")
                return ReadSlice({"status": "complete"})

            async def wait_for_settlement():
                await settled.wait()
                while (store.status("ffa.system.dsh-readiness", original)["state"] != "succeeded"
                       or store.status("owner", provider)["state"] != "succeeded"):
                    await asyncio.sleep(.01)

            executor = ReadExecutor(store, handle, prepare_runtime=prepare)
            executor.worker = {**previous, "pid": 41}
            scheduler = ReadScheduler(executor, poll_interval=.01)
            with patch.object(store, "schedule_readiness", side_effect=schedule), patch.object(
                store, "retry_readiness", side_effect=retry,
            ) as retry_store, patch("fat_fish.tasks.executor.prior_stopped", side_effect=stopped) as cleanup:
                scheduler.start()
                try:
                    await asyncio.wait_for(wait_for_settlement(), 3)
                finally:
                    await asyncio.wait_for(scheduler.close(), 3)
                cleanup.assert_called_once()
                retry_store.assert_called_once_with(registrations[1], delay=2)

            self.assertEqual(len(registrations), 2)
            self.assertIsNone(registrations[0])
            self.assertIsNotNone(registrations[1])
            self.assertNotEqual(registrations[1], original)
            self.assertEqual(attempts, ["readiness", "readiness", "provider"])
            self.assertEqual(executor.startup_readiness, "ready")
            self.assertIsNone(store.expired_execution())

    async def test_startup_readiness_retries_once_and_leaves_the_queue_available_during_backoff(self):
        import asyncio
        from unittest.mock import patch
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice
        from fat_fish.tasks.scheduler import ReadScheduler

        for outcome in ("recovered", "failed_again", "first_success"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root:
                store = TaskStore(Path(root) / "queue.db")
                reads = []
                attempted = asyncio.Event()

                async def prepare(_):
                    reads.append("readiness")
                    attempts = reads.count("readiness")
                    if attempts == 2 or outcome == "first_success":
                        attempted.set()
                    if outcome == "failed_again" or (outcome == "recovered" and attempts == 1):
                        raise PermissionError("synthetic startup failure")
                    return True

                async def handle(_):
                    reads.append("provider")
                    return ReadSlice({"status": "complete"})

                task = store.submit("owner", "read", {}, priority=1, expires=store.clock() + 60)
                executor = ReadExecutor(store, handle, prepare_runtime=prepare)
                scheduler = ReadScheduler(executor, poll_interval=.01)
                with patch("fat_fish.tasks.scheduler._READINESS_RETRY_DELAY", .3):
                    scheduler.start()
                    try:
                        await asyncio.wait_for(attempted.wait(), 3)
                        await asyncio.sleep(.4)
                    finally:
                        await asyncio.wait_for(scheduler.close(), 3)

                self.assertEqual(store.status("owner", task)["state"], "succeeded")
                self.assertEqual(reads, ["readiness", "provider"] +
                                 ([] if outcome == "first_success" else ["readiness"]))
                self.assertEqual(executor.startup_readiness, "degraded" if outcome == "failed_again" else "ready")

    async def test_close_drains_claimed_slice_without_claiming_next(self):
        import asyncio
        from fat_fish.tasks.executor import ReadExecutor, ReadSlice
        from fat_fish.tasks.scheduler import ReadScheduler

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            expires = store.clock() + 60
            first = store.submit("fixture", "first", {}, priority=1, expires=expires)
            second = store.submit("fixture", "second", {}, priority=2, expires=expires)
            started = asyncio.Event()
            release = asyncio.Event()

            async def handler(lease):
                self.assertEqual(lease.task_id, first)
                started.set()
                await release.wait()
                return ReadSlice({"ok": True})

            scheduler = ReadScheduler(ReadExecutor(store, handler))
            scheduler.start()
            scheduler.start()
            await asyncio.wait_for(started.wait(), 2)
            closing = asyncio.create_task(scheduler.close())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            self.assertIsNone(store.claim(2))
            release.set()
            await asyncio.wait_for(closing, 2)
            self.assertEqual(store.claim(2).task_id, second)



class OwnerReadTaskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from unittest.mock import patch

        probe = patch("fat_fish.tasks.owner_reads.read_video_play_count", return_value=300)
        probe.start()
        self.addCleanup(probe.stop)

    async def test_long_summary_yields_each_segment_without_changing_read_coverage(self):
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.dsh_sessions import SessionScope
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        scope = SessionScope("bot", "owner", "private", "reading")
        document = {"source": {"kind": "video"}, "status": "complete", "authentication": "anonymous",
                    "origin": "bot_exploration", "reading_mode": "public_subtitles",
                    "text": "甲" * 4400 + "乙" * 4400 + "丙"}
        checkpoint = {"summary_evidence": document}
        summarize = AsyncMock(side_effect=[{"status": "generated", "text": part} for part in ("甲", "乙", "丙")])
        allowed = AsyncMock(return_value=True)
        for _ in range(2):
            pending, material = await OwnerReadTasks._summarize_segments(checkpoint, scope, summarize, allowed)
            self.assertIsNone(material)
            self.assertEqual(pending.resume_after, 0)
            checkpoint = pending.document
        pending, material = await OwnerReadTasks._summarize_segments(checkpoint, scope, summarize, allowed)
        self.assertIsNone(pending)
        self.assertEqual(material["text"], "甲\n乙\n丙")
        self.assertEqual(material["status"], "complete")
        self.assertEqual([len(call.args[1]["text"]) for call in summarize.await_args_list], [4400, 4400, 1])

    async def test_scoped_result_and_revocation(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(address, "owner"), "1", 0, "/bili read")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "queue.db"
            first = OwnerReadTasks(path, lambda: runtime, lambda: {"global_features": {"webresearch": True}})
            task_id = first.submit(message, "owner-id", "https://www.bilibili.com/opus/1234")
            instance = OwnerReadTasks(path, lambda: runtime, lambda: {"global_features": {"webresearch": True}})
            self.assertIsNone(instance.store.status("wrong-scope", task_id))
            mock = AsyncMock(return_value='{"status":"partial","metadata":{"title":"fixture"}}')
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", mock):
                self.assertTrue(await instance.scheduler.executor.run_once())
            self.assertEqual(instance.status(message, "owner-id", task_id)["state"], "succeeded")
            runtime.authorize = lambda _: None
            with self.assertRaises(PermissionError):
                instance.status(message, "owner-id", task_id)



    async def test_rebinding_fences_queued_and_completed_reads(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(address, "owner"), "1", 0, "/bili read")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        url = "https://www.bilibili.com/opus/1234"
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}})
            existing = tasks.submit(message, "owner-id", url)
            lease = tasks.store.claim(15)
            tasks.store.finish(lease, state="succeeded", document={"text": "former account evidence"})
            queued = tasks.submit(replace(message, message_id="2"), "owner-id", url)
            self.assertEqual(tasks.status(message, "owner-id", existing)["state"], "succeeded")
            mock = AsyncMock(return_value='{"status":"partial","text":"current account evidence"}')
            with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "43"}):
                for stale in (existing, queued):
                    self.assertEqual(tasks.status(message, "owner-id", stale),
                                     {"state": "expired", "result": {"reason": "platform_account_changed"}})
                self.assertTrue(tasks._account_current({"daily_summary": {"account": "43"}}))
                self.assertTrue(tasks._account_current({"exploration": {"bot": "43"}}))
                self.assertFalse(tasks._account_current({}))
                with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", mock):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                    mock.assert_not_awaited()
                    fresh = tasks.submit(replace(message, message_id="3"), "owner-id", url)
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                self.assertEqual(tasks.status(message, "owner-id", fresh)["result"]["text"],
                                 "current account evidence")

    async def test_frame_task_requires_verified_single_part_and_returns_only_partial_evidence(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(address, "owner"), "parent", 0, "/bili read")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        url = "https://www.bilibili.com/video/BV1FAke00000"
        capture = AsyncMock(return_value={"status": "partial", "requested_sample_seconds": [2, 6, 10, 14]})
        memory = AsyncMock()
        with tempfile.TemporaryDirectory() as root:
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}}, memory_handoff=memory)
            parent = tasks.submit(message, "owner-id", url)
            request = replace(message, message_id="media")
            with patch("fat_fish.external_platform.bili_media.media_tools_configured", return_value=True):
                with self.assertRaises(ValueError):
                    tasks.submit_frames(request, "owner-id", parent)
                lease = tasks.store.claim(15)
                tasks.store.finish(lease, state="succeeded", document={
                    "source": {"kind": "video", "url": url},
                    "metadata": {"duration_seconds": 16, "parts": [{"cid": "99", "number": 1}]},
                })
                task = tasks.submit_frames(request, "owner-id", parent)
            with patch("fat_fish.external_platform.bili_media.read_video_frames", capture):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            capture.assert_awaited_once_with(url, cid="99", duration=16)
            self.assertEqual(tasks.status(request, "owner-id", task)["result"]["status"], "partial")
            memory.assert_not_awaited()

    async def test_comment_task_reuses_verified_parent_and_rejects_other_scope(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(address, "owner"), "1", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        url = "https://www.bilibili.com/video/BV1FAke00000"
        with tempfile.TemporaryDirectory() as root:
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}})
            parent = tasks.submit(message, "owner-id", url)
            lease = tasks.store.claim(15)
            tasks.store.finish(lease, state="succeeded", document={
                "source": {"kind": "video", "url": url},
                "metadata": {"aid": "42", "parts": [{"cid": "99", "number": 2}]},
            })
            new_message = replace(message, message_id="2")
            other_room = replace(room, thread="other")
            with self.assertRaises(ValueError):
                tasks.submit_comments(replace(new_message, conversation=other_room), "owner-id",
                                      parent, page=2, sort="time")
            task = tasks.submit_comments(new_message, "owner-id", parent, page=2, sort="time")
            mock = AsyncMock(return_value={"status": "sampled", "source": {"kind": "video", "url": url},
                                              "metadata": {"aid": "42"}, "items": [{"id": "201"}]})
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target_comments", mock):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            mock.assert_awaited_once_with(url, aid="42", page=2, sort="time")
            subtitle_message = replace(message, message_id="subtitle")
            with self.assertRaises(ValueError):
                tasks.submit_subtitles(subtitle_message, "owner-id", parent, part=3, language="ai-zh")
            subtitle = tasks.submit_subtitles(subtitle_message, "owner-id", parent, part=2, language="ai-zh")
            subtitle_read = AsyncMock(return_value={"status": "track_unavailable"})
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target_subtitles", subtitle_read):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            subtitle_read.assert_awaited_once_with(url, cid="99", part=2, language="ai-zh")
            self.assertEqual(tasks.status(message, "owner-id", subtitle)["result"]["status"], "track_unavailable")
            third = replace(message, message_id="3")
            with self.assertRaises(ValueError):
                tasks.submit_thread(third, "owner-id", task, page=1, root="999")
            thread = tasks.submit_thread(third, "owner-id", task, page=1, root="201")
            reply = AsyncMock(return_value={"status": "empty_page"})
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target_thread", reply):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            reply.assert_awaited_once_with(url, aid="42", root="201", page=1)
            self.assertEqual(tasks.status(message, "owner-id", thread)["result"]["status"], "empty_page")

            candidate_message = replace(message, message_id="candidates")
            with self.assertRaises(ValueError):
                tasks.submit_reply_candidates(replace(candidate_message, conversation=other_room), "owner-id", parent)
            candidates = tasks.submit_reply_candidates(candidate_message, "owner-id", parent)
            candidate_read = AsyncMock(return_value={"status": "sampled", "items": [{"comment_id": "29"}]})
            with patch("fat_fish.external_platform.bili_reply_candidates.read_reply_candidates", candidate_read):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            candidate_read.assert_awaited_once_with(url, oid="42", comment_type=1)
            self.assertEqual(tasks.status(message, "owner-id", candidates)["result"], candidate_read.return_value)

            favorite_read = AsyncMock(return_value={"status": "present"})
            with patch.dict("os.environ", {"FFA_BILI_FAVORITE_FOLDER_ID": "91"}), patch(
                "fat_fish.external_platform.bili_favorite_state.read_favorite_state", favorite_read,
            ):
                favorite = tasks.submit_favorite_state(replace(message, message_id="favorite"), "owner-id", parent)
                self.assertTrue(await tasks.scheduler.executor.run_once())
                favorite_read.assert_awaited_once_with(url, aid="42", folder="91")
                self.assertEqual(tasks.status(message, "owner-id", favorite)["result"], {"status": "present"})
                with patch.dict("os.environ", {"FFA_BILI_FAVORITE_FOLDER_ID": "92"}):
                    self.assertEqual(tasks.status(message, "owner-id", favorite)["state"], "expired")


    async def test_bot_authenticated_dynamic_stays_out_of_dsh(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(provider, "owner"), "1", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        summarize = AsyncMock()
        read = AsyncMock(return_value='{"status":"partial","authentication":"verified_bot","text":"fixture"}')
        with tempfile.TemporaryDirectory() as root, patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}},
                                   summarizer=SimpleNamespace(summarize=summarize))
            url = "https://www.bilibili.com/opus/1234"
            task = tasks.submit(message, "owner", url)
            self.assertTrue(await tasks.scheduler.executor.run_once())
            result = tasks.status(message, "owner", task)
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["result"]["text"], "fixture")
            summarize.assert_not_awaited()
            read.assert_awaited_once_with(url, include_comments=True, owner_dynamic=True)

    async def test_video_account_evidence_is_not_shared_with_dsh_even_after_restart(self):
        from dataclasses import replace
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(provider, "owner"), "1", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        summarize = AsyncMock()
        url = "https://www.bilibili.com/video/BV1FAke00000"
        evidence = {"status": "partial", "source": {"kind": "video", "url": url}, "description": "fixture"}
        authenticated = {**evidence, "authentication": "verified_bot"}
        with tempfile.TemporaryDirectory() as root:
            settings = lambda: {"global_features": {"webresearch": True}}
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, settings,
                                   summarizer=SimpleNamespace(summarize=summarize))
            task = tasks.submit(message, "owner", url)
            lease = tasks.store.claim(10)
            self.assertTrue(tasks.store.finish(lease, state="queued", document={"summary_evidence": evidence}))
            self.assertTrue(await tasks.scheduler.executor.run_once())
            result = tasks.status(message, "owner", task)
            self.assertEqual(result["result"]["summary"]["reason"], "public_evidence_unverified")
            self.assertEqual(result["result"]["description"], "fixture")

            second = tasks.submit(replace(message, message_id="2"), "owner", url)
            read = AsyncMock(return_value=json.dumps(authenticated))
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(message, "owner", second)["result"], authenticated)
            summarize.assert_not_awaited()

    async def test_optional_summary_restarts_from_evidence_without_reading_again(self):
        import json
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(provider, "owner"), "1", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        settings = lambda: {"global_features": {"webresearch": True}}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "queue.db"
            summary = AsyncMock(return_value={"status": "unavailable", "reason": "runtime_unavailable"})
            summarizer = SimpleNamespace(summarize=summary)
            tasks = OwnerReadTasks(path, lambda: runtime, settings, summarizer=summarizer)
            task = tasks.submit(message, "owner-id", "https://www.bilibili.com/opus/1234")
            read = AsyncMock(return_value='{"status":"partial","text":"verified input"}')
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read):
                self.assertTrue(await tasks.scheduler.executor.run_once())
                self.assertEqual(tasks.status(message, "owner-id", task)["state"], "queued")
                restarted = OwnerReadTasks(path, lambda: runtime, settings, summarizer=summarizer)
                self.assertTrue(await restarted.scheduler.executor.run_once())
                read.assert_awaited_once()
            search_msg = replace(message, message_id="search")
            search_task = restarted.submit_search(search_msg, "owner-id", "公开关键词")
            search = AsyncMock(return_value={"status": "candidates", "items": [{"title": "候选"}]})
            with patch("fat_fish.tasks.owner_reads.search_videos", search):
                self.assertTrue(await restarted.scheduler.executor.run_once())
            search.assert_awaited_once_with("公开关键词", page=1)
            summary.assert_awaited_once()
            self.assertEqual(restarted.status(message, "owner-id", search_task)["result"]["status"], "candidates")
            self.assertIsNone(restarted.latest_discovery(replace(message, conversation=replace(room, thread="other")), "owner-id"))
            next_event = replace(message, message_id="next")
            with self.assertRaises(ValueError):
                restarted.submit_next_search(next_event, "owner-id", expected_task="different-search")
            self.assertEqual(restarted.latest_discovery(message, "owner-id")["id"], search_task)
            next_task = restarted.submit_next_search(next_event, "owner-id", expected_task=search_task)
            self.assertEqual(restarted.latest_discovery(message, "owner-id")["state"], "queued")
            second_page = AsyncMock(return_value={"status": "candidates", "page": 2, "items": []})
            with patch("fat_fish.tasks.owner_reads.search_videos", second_page):
                self.assertTrue(await restarted.scheduler.executor.run_once())
            second_page.assert_awaited_once_with("公开关键词", page=2)
            self.assertEqual(restarted.status(message, "owner-id", next_task)["result"]["page"], 2)
            failure_event = replace(message, message_id="search-timeout")
            failed_task = restarted.submit_search(failure_event, "owner-id", "另一个公开关键词")
            with patch("fat_fish.tasks.owner_reads.search_videos", AsyncMock(return_value={
                "status": "unavailable", "error": "tool_timeout",
            })):
                self.assertTrue(await restarted.scheduler.executor.run_once())
            retry_event = replace(message, message_id="search-retry")
            with self.assertRaises(ValueError):
                restarted.submit_search_retry(retry_event, "owner-id", expected_task=next_task)
            restarted.submit_search_retry(retry_event, "owner-id", expected_task=failed_task)
            with patch("fat_fish.tasks.owner_reads.search_videos", AsyncMock(return_value={
                "status": "unavailable", "error": "rate_limited",
            })) as retry:
                self.assertTrue(await restarted.scheduler.executor.run_once())
            retry.assert_awaited_once_with("另一个公开关键词", page=1)
            with self.assertRaises(ValueError):
                restarted.submit_search_retry(replace(message, message_id="search-retry-again"), "owner-id",
                                              expected_task=restarted.latest_discovery(message, "owner-id")["id"])
            with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "43"}):
                self.assertIsNone(restarted.latest_discovery(message, "owner-id"))
            anchor = "https://www.bilibili.com/video/BV11TCgz8EFb"
            query_event = replace(message, message_id="related")
            candidate_task = restarted.submit_related_videos(query_event, "owner-id", anchor + "/")
            related = AsyncMock(return_value={"status": "related", "anchor": anchor, "items": []})
            with patch("fat_fish.tasks.owner_reads.related_videos", related):
                self.assertTrue(await restarted.scheduler.executor.run_once())
            related.assert_awaited_once_with(anchor)
            self.assertEqual(restarted.status(message, "owner-id", candidate_task)["result"]["status"], "related")
            with self.assertRaises(ValueError):
                restarted.submit_related_videos(query_event, "owner-id", "https://www.bilibili.com/opus/1234")
            creator_by_uid = replace(message, message_id="creator-uid")
            with self.assertRaises(PermissionError):
                restarted.submit_creator_activity(creator_by_uid, "someone-else", "42")
            with self.assertRaises(ValueError):
                restarted.submit_creator_activity(creator_by_uid, "owner-id", "42/anything")
            uid_task = restarted.submit_creator_activity(creator_by_uid, "owner-id", "42")
            creator_lookup = AsyncMock(return_value={
                "status": "partial", "creator": {"id": "42", "url": "https://space.bilibili.com/42"},
            })
            with patch("fat_fish.external_platform.bili_creator_activity.read_creator_activity", creator_lookup):
                self.assertTrue(await restarted.scheduler.executor.run_once())
            creator_lookup.assert_awaited_once_with("42", source_name=None)
            result = restarted.status(message, "owner-id", uid_task)["result"]
            self.assertEqual(result["creator"]["url"], "https://space.bilibili.com/42")

            creator_event = replace(message, message_id="creator")
            creator_task = restarted.submit_creator_activity(creator_event, "owner-id", anchor)
            source = AsyncMock(return_value=json.dumps({"status": "partial", "metadata": {
                "author_id": "42", "author": "创作者"}}))
            from fat_fish.external_platform.bili_creator_activity import format_creator_activity

            public_activity = {
                "creator": "42", "received": 1, "examined": 1, "has_more": True,
                "next_offset": "first-offset",
                "rows": [{"id": "150", "published_at": 100, "type": "DYNAMIC_TYPE_WORD"}],
            }
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", source), patch(
                "fat_fish.external_platform.bili_creator_activity._read", return_value=public_activity,
            ) as activity:
                self.assertTrue(await restarted.scheduler.executor.run_once())
                self.assertEqual(restarted.latest_discovery(message, "owner-id")["state"], "queued")
                reopened = OwnerReadTasks(path, lambda: runtime, settings, summarizer=summarizer)
                self.assertTrue(await reopened.scheduler.executor.run_once())
            source.assert_awaited_once_with(anchor, public_only=True)
            activity.assert_called_once_with("42")
            result = reopened.status(message, "owner-id", creator_task)["result"]
            self.assertEqual(result["anchor"], anchor)
            self.assertEqual(result["creator"]["id"], "42")
            self.assertNotIn("first-offset", format_creator_activity(result))
            continuation_event = replace(message, message_id="creator-next")
            with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "43"}):
                with self.assertRaises(ValueError):
                    reopened.submit_next_creator_activity(continuation_event, "owner-id")
            page_two = reopened.submit_next_creator_activity(continuation_event, "owner-id")
            with self.assertRaises(ValueError):
                reopened.submit_next_creator_activity(continuation_event, "owner-id")
            public_activity["rows"].append({"id": "151", "published_at": 98, "type": "DYNAMIC_TYPE_WORD"})
            public_activity["received"] = public_activity["examined"] = 2
            with patch("fat_fish.external_platform.bili_creator_activity._read",
                       return_value=public_activity) as activity:
                self.assertTrue(await reopened.scheduler.executor.run_once())
            activity.assert_called_once_with("42", "first-offset")
            result = reopened.status(message, "owner-id", page_two)["result"]
            self.assertEqual(result["pagination"]["page"], 2)
            self.assertEqual(result["pagination"]["continuation"], "unverified")
            self.assertNotIn("creator_continuation", result)
            self.assertEqual([item["url"] for item in result["items"]], ["https://www.bilibili.com/opus/151"])
            with self.assertRaises(ValueError):
                reopened.submit_next_creator_activity(continuation_event, "owner-id")
            summary.assert_awaited_once()
            status = restarted.status(message, "owner-id", task)
            self.assertEqual(status["state"], "succeeded")
            self.assertEqual(status["result"]["text"], "verified input")
            self.assertEqual(status["result"]["summary"]["status"], "unavailable")
            self.assertEqual(summary.await_args.args[0].task, task)



    async def test_exploration_round_reads_distinct_selected_videos_and_collects_partial_outcomes(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "test")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(provider, "owner"), "batch", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        topic_a, topic_b = "定格动画小剧场", "开源硬件总线"
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "user": {"owner": {"enabled": True, "revision": 7, "topics": {topic_a: {}, topic_b: {}}}},
            "bot": {"42": {"enabled": True, "revision": 3, "topics": {"公开主题": {}}}},
        }}
        urls = tuple("https://www.bilibili.com/video/" + native
                     for native in ("BV11TCgz8EFb", "BV1i24P6rEmt", "BV1QUW46oEHM"))
        delivered = "https://www.bilibili.com/video/BV1FAke00000"
        pending = "https://www.bilibili.com/video/BV1FAke00001"
        rows = {topic_a: (delivered, pending, urls[0], urls[0] + "/", urls[1]), topic_b: (urls[0], urls[2])}
        search = AsyncMock(side_effect=lambda topic: {"status": "candidates", "items": [
            {"url": url, "title": "合成候选", "duration": "45:00"} for url in rows[topic]
        ]})
        discovery = AsyncMock()
        choices = AsyncMock()
        single_choice = AsyncMock()
        summarize = AsyncMock(return_value={"status": "generated"})

        async def read_video(url, **kwargs):
            kind = ("complete", "partial", "unavailable")[urls.index(url)]
            return json.dumps({"status": kind, "reading_mode": "public_subtitles", "authentication": "anonymous",
                               "source": {"kind": "video", "url": url, "native_id": url.rsplit("/", 1)[-1]},
                               "text": "取证样本"})

        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                patch("fat_fish.tasks.owner_reads.search_videos", search), \
                patch("fat_fish.tasks.owner_reads.discover_videos", discovery), \
                patch("fat_fish.tasks.owner_reads.bilibili_read._check_bili_cooldown"), \
                patch("fat_fish.tasks.owner_reads.bilibili_read.probe_public_video_subtitles",
                      new_callable=AsyncMock) as probe, \
                patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", side_effect=read_video) as reader:
            memory = AsyncMock(return_value="accepted")
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, lambda: config,
                                   summarizer=SimpleNamespace(choose=single_choice, choose_many=choices,
                                                              summarize=summarize),
                                   memory_handoff=memory)
            tasks.recommendations = SimpleNamespace()
            now = [100]
            tasks.store.clock = lambda: now[0]
            token = tasks.store.claim_recommendation("owner", delivered)
            tasks.store.settle_recommendation("owner", delivered, token, submitted=True)
            tasks.store.claim_recommendation("owner", pending)
            ident = tasks.submit_exploration(event, "owner", deliver_on_complete=True)
            for _ in range(2):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            saved = tasks.store.claim(10)
            searched_topics = [call.args[0] for call in search.await_args_list]
            self.assertCountEqual(searched_topics, (topic_a, topic_b))
            order = (urls[0], urls[2], urls[1]) if searched_topics[0] == topic_a else urls
            self.assertEqual(tuple(row[0] for row in saved.checkpoint["batch_selection"]), order)
            self.assertTrue(tasks.store.finish(saved, state="queued", document=saved.checkpoint))
            for _ in range(12):
                await tasks.scheduler.executor.run_once()
            now[0] += 6
            self.assertTrue(await tasks.scheduler.executor.run_once())
            current = tasks.status(event, "owner")
            self.assertEqual(current, tasks.status(event, "owner", ident))
            result = current["result"]
            self.assertEqual((result["status"], result["attempted"]), ("batch_complete", 3))
            self.assertEqual([item["status"] for item in result["items"]], ["complete", "partial"])
            self.assertTrue(result["recommendation_review"])
            self.assertNotIn("https://", PlatformGateway._format_bili_task_status(current))
            self.assertCountEqual(tuple(call.args[0] for call in reader.await_args_list), order)
            topic_by_video = {call.args[1]["source"]["url"]: call.kwargs.get("recommendation_topic")
                              for call in summarize.await_args_list}
            self.assertEqual(topic_by_video, {urls[0]: searched_topics[0], urls[1]: topic_a})
            discovery.assert_not_awaited()
            probe.assert_not_awaited()
            choices.assert_not_awaited()
            single_choice.assert_not_awaited()
            memory.assert_awaited_once()

    async def test_owner_exploration_rotates_topics_and_stops_after_a_platform_limit(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        topics = OwnerReadTasks._owner_round_topics(("甲主题", "乙主题", "丙主题", "甲主题"), 2, 2)
        self.assertEqual(topics, ("丙主题", "甲主题"))
        plan = {"kind": "owner", "topic": topics[0], "topics": topics, "videos_per_run": 2}
        handler = SimpleNamespace()
        lease = SimpleNamespace(payload={"exploration": plan})
        limited = {"status": "unavailable", "error": "rate_limited", "reason": "B 站暂时限制搜索"}
        search = AsyncMock(return_value=limited)
        with patch("fat_fish.tasks.owner_reads.search_videos", search):
            result = await OwnerReadTasks._owner_candidate_slice(handler, lease, {}, AsyncMock(return_value=True))
        self.assertTrue(result.failed)
        self.assertEqual(result.document, limited)
        search.assert_awaited_once_with("丙主题")

    async def test_owner_context_keeps_verified_title_when_subtitles_and_samples_are_missing(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        evidence = {
            "status": "partial", "authentication": "anonymous", "subtitle_read": "over_budget",
            "source": {"kind": "video", "url": url, "native_id": "BV11TCgz8EFb"},
            "metadata": {"aid": "123", "title": "详细讲解帆船如何迎风前进", "duration_seconds": 2300},
            "comments": {"status": "unavailable", "items": []},
            "danmaku": {"status": "unavailable", "items": []},
        }
        handler = SimpleNamespace()
        authorize = AsyncMock(return_value=True)
        with patch("fat_fish.external_platform.bili_media.media_tools_configured", return_value=False):
            owner = await OwnerReadTasks._explore_public_context(handler, {"context_evidence": evidence},
                                                                authorize, owner_interest=True)
            assistant = await OwnerReadTasks._explore_public_context(handler, {"context_evidence": evidence}, authorize)
        self.assertEqual(owner.document["summary_evidence"]["metadata"]["title"], evidence["metadata"]["title"])
        self.assertEqual(owner.document["summary_evidence"]["status"], "partial")
        self.assertEqual(owner.document["summary_evidence"]["subtitle_read"], "over_budget")
        self.assertTrue(assistant.failed)

    async def test_exploration_uses_bot_topics_and_rejects_out_of_set_selection(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        provider = ProviderId("qq", "test")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(provider, "owner"), "7", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 3, "topics": {"公共主题": {}}}},
            "user": {"owner": {"enabled": True, "topics": {"私人主题": {}}}},
        }}
        url = "https://www.bilibili.com/video/BV1FAke00000/"
        candidate = {"url": url, "title": "示例"}
        search = AsyncMock(return_value={"status": "candidates", "items": [candidate]})
        choose = AsyncMock(return_value="https://www.bilibili.com/video/BV1xx411c7mD/")
        read = AsyncMock(return_value='{"status":"partial","source":{"kind":"video",'
                                          '"url":"https://www.bilibili.com/video/BV1FAke00000",'
                                          '"native_id":"BV1FAke00000"},"authentication":"anonymous","text":"evidence"}')
        summary = AsyncMock(return_value={"status": "generated", "text": "fixture"})
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                patch("fat_fish.tasks.owner_reads.discover_videos", search), \
                patch("fat_fish.tasks.owner_reads.bilibili_read.probe_public_video_subtitles",
                      new_callable=AsyncMock, return_value="listed") as probe, \
                patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, lambda: config,
                                   summarizer=SimpleNamespace(choose=choose, summarize=summary))
            ident = tasks.submit_exploration(event, "owner")
            self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertTrue(await tasks.scheduler.executor.run_once())
            search.assert_awaited_once_with("公共主题", ())
            probe.assert_awaited_once_with(url)
            self.assertEqual(choose.await_args.args[2], [candidate])
            read.assert_not_awaited()
            self.assertEqual(tasks.status(event, "owner", ident)["result"],
                             {"status": "skipped", "reason": "invalid_choice"})
            choose.return_value = url
            good = tasks.submit_exploration(replace(event, message_id="8"), "owner")
            for _ in range(5):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            result = tasks.status(event, "owner", good)["result"]
            self.assertEqual(result["origin"], "bot_exploration")
            self.assertEqual(result["summary"]["status"], "generated")
            read.assert_awaited_once_with(url.rstrip('/'), public_only=True, read_subtitles=False)

            search.return_value = {"status": "candidates", "items": [
                {"url": "https://www.bilibili.com/video/BV1xx411c7mD/", "title": "另一条公开视频"},
            ]}
            revoked = tasks.submit_exploration(replace(event, message_id="9"), "owner")
            self.assertTrue(await tasks.scheduler.executor.run_once())
            config["external_interests"]["bot"]["42"]["revision"] += 1
            self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(event, "owner", revoked)["state"], "failed")
            read.assert_awaited_once()

    async def test_exploration_does_not_read_on_choice_failure(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.external_platform.dsh_evidence import CandidateChoice
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        handler = SimpleNamespace(summarizer=SimpleNamespace(choose=AsyncMock()))
        lease = SimpleNamespace(payload={"exploration": {"topic": "example"}},
                                checkpoint={"readable_candidates": [{"url": "https://www.bilibili.com/video/BV1FAke00000/"}]})
        with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", new_callable=AsyncMock) as read, \
                patch("fat_fish.tasks.owner_reads.discover_videos", new_callable=AsyncMock) as feed:
            for reason, status, failed in (
                ("no_suitable_candidate", "skipped", False),
                ("invalid_choice", "skipped", False),
                ("runtime_unavailable", "unavailable", True),
                ("invalid_candidates", "unavailable", True),
            ):
                handler.summarizer.choose.return_value = CandidateChoice(reason=reason)
                result = await OwnerReadTasks._explore_slice(handler, lease, None, AsyncMock(return_value=True))
                self.assertEqual(result.document, {"status": status, "reason": reason})
                self.assertIs(result.failed, failed)
            read.assert_not_awaited()
            feed.assert_not_awaited()

    async def test_exploration_probes_three_candidates_and_keeps_publicly_accessible_empty_catalog(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.external_platform.dsh_evidence import CandidateChoice
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        durations = ["22:01", "13:25", "", "5:3", "15:00", "16:67", "00:15:01"]
        candidates = [{"url": f"https://www.bilibili.com/video/BV1FAke0000{index}/", "duration": duration}
                      for index, duration in enumerate(durations)]
        selection = CandidateChoice(url=candidates[2]["url"])
        choose = AsyncMock(return_value=selection)
        handler = SimpleNamespace(summarizer=SimpleNamespace(choose=choose))
        lease = SimpleNamespace(payload={"exploration": {"topic": "example"}},
                                checkpoint={"candidates": candidates})
        authorize = AsyncMock(return_value=True)
        with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", new_callable=AsyncMock) as read, \
                patch("fat_fish.tasks.owner_reads.discover_videos", new_callable=AsyncMock) as feed, \
                patch("fat_fish.tasks.owner_reads.bilibili_read.probe_public_video_subtitles",
                      new_callable=AsyncMock, side_effect=["empty", "listed", "over_budget"]) as probe:
            for index, expected in enumerate(candidates[:3], 1):
                self.assertFalse(OwnerReadTasks._slice_uses_dsh(lease.payload, lease.checkpoint))
                result = await OwnerReadTasks._explore_slice(handler, lease, None, authorize)
                self.assertEqual(result.resume_after, 0)
                self.assertEqual(probe.await_count, index)
                self.assertEqual(probe.await_args.args, (expected["url"],))
                lease.checkpoint = result.document
                choose.assert_not_awaited()
            self.assertTrue(OwnerReadTasks._slice_uses_dsh(lease.payload, lease.checkpoint))
            result = await OwnerReadTasks._explore_slice(handler, lease, None, authorize)
            self.assertEqual(result.document, {"selection": selection.url})
            self.assertEqual(choose.await_args.args[2], [{**candidates[0], "subtitle_catalog": "empty"}, candidates[1],
                                                        {**candidates[2], "subtitle_catalog": "over_budget"}])
            choose.assert_awaited_once()
            read.assert_not_awaited()
            feed.assert_not_awaited()

    async def test_exploration_without_subtitles_summarizes_public_context_without_creating_card(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "start", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 1, "topics": {"Public": {}}}},
        }}
        bvid = "BV1FAke00000"
        url = f"https://www.bilibili.com/video/{bvid}"
        metadata = {"aid": "123", "duration_seconds": 38,
                    "parts": [{"number": 1, "cid": "456", "duration_seconds": 38}]}
        base = {"status": "partial", "authentication": "anonymous", "description": "短片说明",
                "source": {"kind": "video", "native_id": bvid, "url": url}, "metadata": metadata}
        comments = {"status": "sampled", "items": [{"text": "观众看法"}]}
        danmaku = {"status": "sampled", "items": [{"text": "弹幕看法", "time_seconds": 8}]}
        media = {"status": "partial", "requested_sample_seconds": [5, 15, 25, 35],
                 "audio": {"status": "sampled"}}
        model = SimpleNamespace(choose=AsyncMock(return_value=url), summarize=AsyncMock(
            return_value={"status": "generated", "text": "内容概括：观众谈到画面节奏。"}))
        memory = AsyncMock(return_value="accepted")
        write_interaction = SimpleNamespace(submit=AsyncMock())
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                patch("fat_fish.tasks.owner_reads.discover_videos", AsyncMock(return_value={"items": [{"url": url}]})), \
                patch("fat_fish.tasks.owner_reads.bilibili_read.probe_public_video_subtitles", AsyncMock(return_value="empty")), \
                patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", AsyncMock(return_value=json.dumps(base))) as read, \
                patch("fat_fish.integrations.bili_chat_video._read_video_comments",
                      AsyncMock(return_value=comments)) as comment_sample, \
                patch("fat_fish.integrations.bili_chat_video._read_video_danmaku",
                      AsyncMock(return_value=danmaku)) as danmaku_sample, \
                patch("fat_fish.external_platform.bili_media.media_tools_configured", return_value=True), \
                patch("fat_fish.external_platform.bili_media.read_video_frames", AsyncMock(return_value=media)) as frames:
            tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime, lambda: config,
                                   summarizer=model, memory_handoff=memory, autonomous_comments=write_interaction)
            task = tasks.submit_exploration(event, "owner")
            for _ in range(10):
                if tasks.status(event, "owner", task)["state"] == "succeeded":
                    break
                self.assertTrue(await tasks.scheduler.executor.run_once())
            result = tasks.status(event, "owner", task)["result"]
        self.assertEqual(result["reading_mode"], "public_context_sample")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["comments"]["items"], comments["items"])
        self.assertEqual(result["danmaku"]["items"], danmaku["items"])
        self.assertEqual(result["local_media"]["audio_signal"], "sampled")
        self.assertEqual(result["summary"]["status"], "generated")
        read.assert_awaited_once_with(url, public_only=True, read_subtitles=False)
        comment_sample.assert_awaited_once()
        danmaku_sample.assert_awaited_once()
        self.assertTrue(comment_sample.await_args.kwargs["expanded"])
        self.assertTrue(danmaku_sample.await_args.kwargs["expanded"])
        self.assertEqual(frames.await_args.kwargs["public_workspace"].name, "ffa-public-exploration")
        memory.assert_not_awaited()
        write_interaction.submit.assert_not_awaited()

    async def test_exploration_stops_probing_on_platform_restriction_or_revocation(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        candidates = [{"url": "https://www.bilibili.com/video/BV1FAke00000/"},
                      {"url": "https://www.bilibili.com/video/BV1FAke00001/"}]
        handler = SimpleNamespace(summarizer=SimpleNamespace(choose=AsyncMock()))
        lease = SimpleNamespace(payload={"exploration": {"topic": "example"}},
                                checkpoint={"candidates": candidates})
        with patch("fat_fish.tasks.owner_reads.bilibili_read.probe_public_video_subtitles",
                   new_callable=AsyncMock) as probe, \
                patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", new_callable=AsyncMock) as read:
            probe.return_value = "blocked"
            result = await OwnerReadTasks._explore_slice(handler, lease, None, AsyncMock(return_value=True))
            self.assertEqual(result.document, {"status": "unavailable", "reason": "subtitle_catalog_blocked"})
            self.assertTrue(result.failed)
            self.assertIsNone(result.resume_after)
            probe.assert_awaited_once_with(candidates[0]["url"])

            probe.reset_mock()
            probe.side_effect = ["unavailable", "empty"]
            first = await OwnerReadTasks._explore_slice(handler, lease, None, AsyncMock(return_value=True))
            self.assertEqual(first.resume_after, 0)
            result = await OwnerReadTasks._explore_slice(
                handler, SimpleNamespace(payload=lease.payload, checkpoint=first.document),
                None, AsyncMock(return_value=True))
            self.assertEqual(result.document, {"readable_candidates": [
                {**candidates[0], "subtitle_catalog": "unavailable"},
                {**candidates[1], "subtitle_catalog": "empty"},
            ]})
            self.assertEqual([call.args[0] for call in probe.await_args_list], [row["url"] for row in candidates])
            probe.side_effect = None
            probe.return_value = "listed"
            with self.assertRaises(PermissionError):
                await OwnerReadTasks._explore_slice(handler, lease, None, AsyncMock(side_effect=[True, False]))
            handler.summarizer.choose.assert_not_awaited()
            read.assert_not_awaited()




    async def test_curated_public_dynamic_joins_autonomous_evidence_only_after_complete_read(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "start", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 1, "topics": {"Public": {}}}},
        }}
        model = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock(return_value={"status": "generated"}))
        memory = AsyncMock(return_value="accepted")
        url = "https://www.bilibili.com/opus/1234"
        read = AsyncMock(return_value='{"status":"complete","authentication":"anonymous","text":"public"}')
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read):
            tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime, lambda: config,
                                   summarizer=model, memory_handoff=memory)
            task = tasks.submit_exploration(event, "owner", url)
            for _ in range(3):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(event, "owner", task)["result"]["experience"], "accepted")
            read.assert_awaited_once_with(url, include_comments=True, public_only=True)
            memory.assert_awaited_once()
            read.return_value = '{"status":"partial","authentication":"anonymous"}'
            partial = tasks.submit_exploration(replace(event, message_id="partial"), "owner",
                                               "https://www.bilibili.com/opus/1235")
            for _ in range(2):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertNotIn("experience", tasks.status(event, "owner", partial)["result"])
            memory.assert_awaited_once()

    async def test_exploration_preflight_excludes_seen_and_low_views_before_deep_read(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        account = ProviderId("qq", "fixture")
        event = MessageEvent(Conversation(account, "bot", ChatKind.PRIVATE, "owner", "default"),
                             Account(account, "owner"), "explore-seed", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        settings = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 1, "topics": {"Public": {}}}},
        }}
        seen = "https://www.bilibili.com/video/BV11TCgz8EFb"
        low = "https://www.bilibili.com/video/BV1xx411c7mD"
        fresh = "https://www.bilibili.com/video/BV1BBpozAEDB"
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, lambda: settings,
                                   summarizer=SimpleNamespace(choose=AsyncMock()))
            tasks.store.remember_exploration_read("42", "owner", seen)
            self.assertFalse(tasks.store.exploration_source_seen("42", "owner", seen, explicit=True))

            eligible = await tasks._filter_exploration_candidates(
                SimpleNamespace(payload={"principal": "owner", "exploration": {"bot": "42"}}),
                [{"url": seen, "views": 800}, {"url": low, "views": 299}, {"url": fresh, "views": 300}],
            )
            self.assertEqual([item["url"] for item in eligible], [fresh])

            document = {"status": "partial", "authentication": "anonymous", "source": {
                "kind": "video", "url": low, "native_id": low.rsplit("/", 1)[-1]},
            }
            with patch("fat_fish.tasks.owner_reads.read_video_play_count", return_value=299) as count, patch(
                    "fat_fish.integrations.bili_chat_video.video_overview",
                    AsyncMock(return_value=(document, document))) as deep_read:
                task = tasks.submit_exploration(event, "owner", low)
                self.assertTrue(await tasks.scheduler.executor.run_once())
                count.assert_not_awaited()
                deep_read.assert_awaited_once()
                self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(event, "owner", task)["result"]["status"], "partial")

    async def test_owner_exploration_recommends_qualified_video_independently_of_complete_reading(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "push", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "user": {"owner": {"enabled": True, "revision": 7, "topics": {"主人兴趣": {}}}},
            "bot": {"42": {"enabled": True, "revision": 1, "topics": {"Public": {}}}},
        }}
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        cases = ((False, "complete", True), (True, "complete", True), (True, "complete", False),
                 (True, "partial", True), (True, "partial", False))
        for enabled, coverage, eligible in cases:
            evidence = {"source": {"url": url, "kind": "video", "native_id": "BV11TCgz8EFb"},
                        "status": coverage, "authentication": "anonymous",
                        "reading_mode": "public_subtitles" if coverage == "complete" else "public_context_sample",
                        "metadata": {"title": "A public short film"}, "text": "Public sample"}
            with self.subTest(enabled=enabled, coverage=coverage, eligible=eligible), \
                    tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                    patch("fat_fish.tasks.owner_reads.bilibili_read.read_target",
                          AsyncMock(return_value=json.dumps(evidence))):
                prepared = "This little animation might be right up your alley."
                model = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock(return_value={
                    "status": "generated", "text": "A short film about animation.", "recommendation_eligible": eligible,
                    "recommendation_text": prepared,
                }))
                draft = AsyncMock(return_value="I think you might like this little animation." if coverage == "complete" else None)
                memory = AsyncMock(return_value="accepted")
                offer = Mock(return_value=None)
                tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime, lambda: config,
                                       summarizer=model, memory_handoff=memory,
                                       public_text=lambda _: SimpleNamespace(suggest_recommendation=draft))
                tasks.recommendations = SimpleNamespace(enqueue_exploration_candidate=offer)
                tasks._learn_from_reading = AsyncMock()
                task = tasks.submit_exploration(event, "owner", url, deliver_on_complete=enabled)
                expected = enabled and eligible
                for _ in range(2 + 2 * expected + (coverage == "complete")):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                result = tasks.status(event, "owner", task)["result"]
                self.assertEqual(result["status"], coverage)
                self.assertEqual(model.summarize.call_args.kwargs.get("assess_recommendation", False), enabled)
                if coverage == "complete":
                    self.assertEqual(result["experience"], "accepted")
                    memory.assert_awaited_once()
                else:
                    self.assertNotIn("experience", result)
                    memory.assert_not_awaited()
                if expected:
                    draft.assert_awaited_once()
                    offer.assert_called_once()
                    origin, principal, source_task, completed = offer.call_args.args
                    self.assertEqual((origin.conversation, principal, source_task), (room, "owner", task))
                    self.assertEqual(completed["source"]["url"], url)
                    self.assertEqual(completed["status"], coverage)
                    self.assertEqual(offer.call_args.kwargs["message_text"], draft.return_value or prepared)
                    self.assertNotIn("recommendation_text", completed["summary"])
                else:
                    draft.assert_not_awaited()
                    offer.assert_not_called()

    async def test_owner_recommendation_scopes_bot_subtitles_to_current_private_draft(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "push", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "user": {"owner": {"enabled": True, "revision": 7, "topics": {"动画小剧场": {}}}},
        }}
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        source = {"url": url, "kind": "video", "native_id": "BV11TCgz8EFb"}
        anonymous = {"source": source, "status": "partial", "reading_mode": "public_context_sample",
                     "authentication": "anonymous", "metadata": {"title": "动画小剧场"}, "description": "公开简介"}
        text = "只供私聊撰稿的测试字幕"
        verified = {"source": source, "status": "partial", "authentication": "verified_bot",
                    "subtitles": {"sample": [{"text": f"{text}{index}"} for index in range(15)]}}
        for scenario in ("private", "public", "revoked", "cooldown", "mismatched_video"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as root, \
                    patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
                summary = AsyncMock(return_value={"status": "generated", "text": "内容概括：公开简介。",
                                                  "recommendation_eligible": True})
                model = SimpleNamespace(choose=AsyncMock(), summarize=summary)
                draft = AsyncMock(return_value="这条动画小剧场或许合你口味。")
                offer = Mock()
                tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime, lambda: config, summarizer=model,
                                       public_text=lambda _: SimpleNamespace(suggest_recommendation=draft))
                tasks.recommendations = SimpleNamespace(enqueue_exploration_candidate=offer)
                delivery = {"channel": "bilibili_mention" if scenario == "public" else "bilibili_dm",
                            "bot": "42", "expires": tasks.store.clock() + 1200}
                tasks.store.set_recommendation_plan("owner", delivery, authorize=lambda: True)

                async def read(target, **options):
                    if options.get("public_only"):
                        return json.dumps(anonymous)
                    if scenario == "revoked":
                        tasks.store.set_recommendation_plan("owner", None, authorize=lambda: True)
                    if scenario == "cooldown":
                        raise OSError("platform temporarily unavailable")
                    if scenario == "mismatched_video":
                        return json.dumps({**verified, "source": {**source, "native_id": "BV1QUW46oEHM"}})
                    return json.dumps(verified)

                reader = AsyncMock(side_effect=read)
                with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", reader):
                    task = tasks.submit_exploration(event, "owner", url, deliver_on_complete=True)
                    for _ in range(3 if scenario == "revoked" else 4):
                        self.assertTrue(await tasks.scheduler.executor.run_once())
                self.assertEqual(reader.await_count, 1 if scenario == "public" else 2)
                self.assertNotIn(text, repr(summary.await_args.args[1]))
                status = tasks.status(event, "owner", task)
                self.assertNotIn(text, repr(status))
                if scenario == "revoked":
                    draft.assert_not_awaited()
                    offer.assert_not_called()
                else:
                    draft.assert_awaited_once()
                    self.assertEqual(draft.await_args.kwargs["private"], scenario != "public")
                    attachment = draft.await_args.kwargs.get("private_evidence")
                    if scenario == "private":
                        lines = attachment["subtitles"].splitlines()
                        self.assertEqual(lines, [f"{text}{index}" for index in range(15)])
                    else:
                        self.assertIsNone(attachment)
                    offer.assert_called_once()
                    self.assertNotIn(text, repr(offer.call_args.args[3]))
                    self.assertEqual(status["result"]["recommendation_preview"], offer.call_args.kwargs["message_text"])
                    from fat_fish.gateway.platform_gateway import PlatformGateway

                    receipt = PlatformGateway._format_bili_task_status(status)
                    self.assertIn(draft.return_value, receipt)
                    self.assertNotIn("公开简介。", receipt)

    async def test_private_recommendation_reuses_focused_subtitles_for_verified_part(self):
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        part = {"number": 1, "cid": "456", "duration_seconds": 90}
        public = {"subtitle_read": "unavailable"}
        source = {"kind": "video", "url": url, "native_id": "BV11TCgz8EFb"}
        text = "已登录后取得的样本"
        track = {"source": source, "part": 1, "cid": "456", "status": "partial",
                 "subtitles": {"sample_lines": 1, "sample": [{"text": text}]}}
        read = AsyncMock(side_effect=[track, {**track, "cid": "789"}])
        with patch("fat_fish.integrations.bilibili_read.read_target_subtitles", read), patch(
            "fat_fish.integrations.bilibili_read.read_public_video_subtitle_part", new_callable=AsyncMock,
        ) as anonymous:
            proof = await OwnerReadTasks._read_private_recommendation_subtitles(url, public, part,
                                                                                AsyncMock(return_value=True))
            mismatched = await OwnerReadTasks._read_private_recommendation_subtitles(url, public, part,
                                                                                     AsyncMock(return_value=True))
        self.assertEqual(proof["subtitles"], text)
        self.assertIsNone(mismatched)
        self.assertEqual(read.await_count, 2)
        self.assertEqual(read.await_args.kwargs, {"part": 1, "cid": "456", "language": "auto"})
        anonymous.assert_not_awaited()

    async def test_multipart_public_subtitles_resume_and_require_verified_parts_before_memory(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "multi-part", 0, "")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        runtime = SimpleNamespace(authorize=lambda _: owner)
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 1, "topics": {"Public": {}}}},
        }}
        url = "https://www.bilibili.com/video/BV1xx411c7mD"
        parts = [{"number": index, "cid": str(20 + index), "duration_seconds": 16} for index in (1, 2)]
        metadata = {"aid": "15", "part_count": 2, "duration_seconds": 32, "parts": parts}
        base = {"status": "partial", "authentication": "anonymous", "metadata": metadata,
                "source": {"kind": "video", "url": url, "native_id": "BV1xx411c7mD"}}
        first = {"subtitle_read": "complete", "text": "first subtitle",
                 "subtitles": {"language": "zh-CN", "coverage_start_seconds": 0, "coverage_end_seconds": 15}}
        second = {**first, "text": "second subtitle"}

        for case in ("all", "missing", "stale", "cooldown"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root, patch.dict(
                    "os.environ", {"FFA_BILI_BOT_UID": "42"}):
                path = Path(root) / "tasks.db"
                current = {**base, "metadata": {**metadata, "aid": "99"}} if case == "stale" else base
                read = AsyncMock(side_effect=[json.dumps({**base, "subtitle_read": "sequential"}), json.dumps(current)])
                track = AsyncMock(side_effect=[first, {"subtitle_read": "unavailable"} if case == "missing"
                                             else {"subtitle_read": "cooldown"} if case == "cooldown" else second])
                model = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock(return_value={"status": "generated"}))
                memory = AsyncMock(return_value="accepted")
                with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", read), patch(
                        "fat_fish.tasks.owner_reads.bilibili_read.read_public_video_subtitle_part", track), patch(
                        "fat_fish.tasks.owner_reads.bilibili_read.read_target_subtitles",
                        AsyncMock(return_value={"status": "unavailable"})), patch(
                        "fat_fish.integrations.bili_chat_video._read_video_comments",
                        AsyncMock(return_value={"status": "unavailable"})), patch(
                        "fat_fish.integrations.bili_chat_video._read_video_danmaku",
                        AsyncMock(return_value={"status": "unavailable"})), patch(
                        "fat_fish.external_platform.bili_media.media_tools_configured", return_value=False):
                    tasks = OwnerReadTasks(path, lambda: runtime, lambda: config, summarizer=model, memory_handoff=memory)
                    task = tasks.submit_exploration(event, "owner", url)
                    for _ in range(2):
                        self.assertTrue(await tasks.scheduler.executor.run_once())
                    self.assertEqual(track.await_count, 1)
                    restarted = OwnerReadTasks(path, lambda: runtime, lambda: config, summarizer=model,
                                               memory_handoff=memory)
                    for _ in range({"all": 4, "missing": 6, "stale": 2, "cooldown": 2}[case]):
                        self.assertTrue(await restarted.scheduler.executor.run_once())
                    result = restarted.status(event, "owner", task)["result"]
                self.assertEqual([call.args[1]["cid"] for call in track.await_args_list], ["21", "22"])
                if case == "all":
                    memory.assert_awaited_once()
                    self.assertEqual(result["experience"], "accepted")
                    self.assertIn("P2：\nsecond subtitle", result["text"])
                else:
                    memory.assert_not_awaited()
                    if case == "stale":
                        model.summarize.assert_not_awaited()
                        self.assertEqual(result["subtitle_read"], "source_unverified")
                    else:
                        self.assertEqual(result["status"], "partial")
                        self.assertIn("P1：\nfirst subtitle", result["text"])
                        self.assertNotIn("second subtitle", result["text"])
                self.assertEqual(read.await_count, 1 if case == "cooldown" else 2)

    async def test_autonomous_comment_separates_proposal_from_write_and_rechecks_policy(self):
        from dataclasses import replace
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        message = MessageEvent(room, Account(address, "owner"), "autonomy", 0, "/bili explore")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner-id"))
        url = "https://www.bilibili.com/opus/1234"
        config = {"global_features": {"webresearch": True},
                  "external_interests": {"bot": {"42": {"enabled": True, "revision": 1, "topics": {"铁路": {}}}}}}
        proposed = AsyncMock(return_value="这个描述细节很清楚")
        agent = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock(return_value={"status": "generated"}))
        revision = [7]
        submit = AsyncMock(return_value={"state": "succeeded"})
        operator = SimpleNamespace(revision=lambda: revision[0], submit=submit)
        result = json.dumps({"status": "complete", "authentication": "anonymous", "text": "人工材料",
                             "source": {"kind": "dynamic", "native_id": "1234", "url": url}})
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, lambda: config,
                                   summarizer=agent, autonomous_comments=operator,
                                   public_text=lambda _: SimpleNamespace(suggest_comment=proposed))
            job = tasks.submit_exploration(message, "owner-id", url)
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", AsyncMock(return_value=result)):
                for _ in range(3):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                proposed.assert_not_awaited()
                submit.assert_not_awaited()
                revision[0] = 8
                self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(message, "owner-id", job)["result"]["interaction"]["state"], "revoked")
            proposed.assert_not_awaited()
            submit.assert_not_awaited()
            other = "https://www.bilibili.com/opus/1235"
            updated = result.replace(url, other).replace('"native_id": "1234"', '"native_id": "1235"')
            fresh = tasks.submit_exploration(replace(message, message_id="fresh-autonomy"), "owner-id", other)
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", AsyncMock(return_value=updated)):
                for _ in range(4):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
                proposed.assert_awaited_once()
                submit.assert_not_awaited()
                self.assertTrue(await tasks.scheduler.executor.run_once())
            submit.assert_awaited_once()
            self.assertEqual(tasks.status(message, "owner-id", fresh)["result"]["interaction"]["state"], "succeeded")

    async def test_chat_media_uses_existing_worker_and_durable_original_conversation(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        message = MessageEvent(Conversation(address, "bot", ChatKind.PRIVATE, "owner", "owner"),
                               Account(address, "owner"), "chat-1", 0, "")
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        source = {"kind": "video", "url": url}
        evidence = {"source": source, "authentication": "anonymous", "status": "partial",
                    "metadata": {"duration_seconds": 16, "parts": [{"number": 1, "cid": "25"}]}}
        recalled = False
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        runtime = SimpleNamespace(authorize=lambda _: admission, connections={
            address: SimpleNamespace(enabled=True, provider=SimpleNamespace(is_recalled=lambda _: recalled)),
        })
        frames = AsyncMock(return_value={"status": "partial", "source": source,
                                         "requested_sample_seconds": [1, 5, 10, 15],
                                         "coverage": "本地采样，未核验画面含义。"})
        local_audio = AsyncMock(return_value={"status": "partial", "source": source, "audio": {"status": "sampled"}})
        asr = AsyncMock()
        with tempfile.TemporaryDirectory() as directory, patch(
            "fat_fish.external_platform.bili_media.media_tools_configured", return_value=True,
        ), patch("fat_fish.external_platform.bili_media.read_video_frames", frames), patch(
            "fat_fish.external_platform.bili_media.read_video_audio", local_audio,
        ), patch(
            "fat_fish.external_platform.bili_audio_transcription.audio_transcription_configured", return_value=True,
        ), patch("fat_fish.external_platform.bili_audio_transcription.transcribe_public_video", asr):
            tasks = OwnerReadTasks(Path(directory) / "tasks.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}})
            task = tasks.submit_chat_media(message, "principal", evidence, mode="local-frames", origin="",
                                           authorize=lambda: True)
            self.assertEqual(tasks.store.discovery_reply_origin(task), "")
            self.assertTrue(await tasks.scheduler.executor.run_once())
            frames.assert_awaited_once_with(url, cid="25", duration=16, include_audio=False)
            result = tasks.status(message, "principal", task)
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["result"]["purpose"], "chat_media")
            receipt = PlatformGateway._format_bili_discovery(result)
            self.assertIn("1 秒、5 秒、10 秒、15 秒", receipt)
            self.assertIn(url, receipt)
            self.assertIn("未核验画面含义", receipt)
            audio_message = replace(message, message_id="chat-audio")
            audio_task = tasks.submit_chat_media(audio_message, "principal", evidence, mode="local-audio",
                                                  origin="", authorize=lambda: True)
            self.assertEqual(tasks.store.discovery_reply_origin(audio_task), "")
            self.assertTrue(await tasks.scheduler.executor.run_once())
            local_audio.assert_awaited_once_with(url, cid="25", duration=16,
                                               public_workspace=Path(directory).resolve() / "ffa-public-audio")
            frames.assert_awaited_once()
            asr.assert_not_awaited()
            audio_result = tasks.status(audio_message, "principal", audio_task)
            self.assertEqual(audio_result["state"], "succeeded")
            self.assertEqual(PlatformGateway._format_bili_discovery(audio_result),
                             "已取得开头的本地音频样本，未转写或上传。")
            with self.assertRaises(PermissionError):
                tasks.submit_chat_media(message, "principal", evidence, mode="transcribe", origin="",
                                        authorize=lambda: False)

            source_message = replace(message, message_id="chat-2")
            tasks.submit_chat_media(source_message, "principal", evidence, mode="transcribe", origin="",
                                    authorize=lambda: True)
            recalled = True
            self.assertTrue(await tasks.scheduler.executor.run_once())
            asr.assert_not_awaited()

    async def test_screenshot_survives_restart_only_in_the_original_outbox(self):
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from PIL import Image
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        message = MessageEvent(Conversation(address, "bot", ChatKind.PRIVATE, "owner", "owner"),
                               Account(address, "owner"), "capture", 0, "")
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        source = {"kind": "video", "url": url}
        evidence = {"source": source, "authentication": "anonymous", "status": "partial",
                    "metadata": {"duration_seconds": 16, "parts": [{"number": 1, "cid": "25"}]}}
        admission = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        runtime = SimpleNamespace(authorize=lambda _: admission, connections={
            address: SimpleNamespace(enabled=True, provider=SimpleNamespace(is_recalled=lambda _: False)),
        })
        with BytesIO() as buffer:
            Image.new("RGB", (64, 32), "blue").save(buffer, format="JPEG")
            media = buffer.getvalue()
        snapshot = {"status": "screenshot", "source": source, "seconds": 8}
        capture = AsyncMock(return_value=(snapshot, media))
        config = lambda: {"global_features": {"webresearch": True}}
        with tempfile.TemporaryDirectory() as directory, patch(
            "fat_fish.external_platform.bili_media.media_tools_configured", return_value=True,
        ), patch("fat_fish.external_platform.bili_media.read_video_screenshot", capture):
            path = Path(directory) / "tasks.db"
            tasks = OwnerReadTasks(path, lambda: runtime, config)
            with self.assertRaises(ValueError):
                tasks.submit_chat_media(message, "principal", evidence, mode="screenshot", origin="",
                                        authorize=lambda: True, timestamp=16)
            task = tasks.submit_chat_media(message, "principal", evidence, mode="screenshot", origin="",
                                           authorize=lambda: True, timestamp=8)
            self.assertTrue(await tasks.scheduler.executor.run_once())
            capture.assert_awaited_once_with(url, cid="25", duration=16, seconds=8,
                                             workspace=path.parent.resolve() / "ffa-public-screenshots")
            recovered = OwnerReadTasks(path, lambda: runtime, config)
            result = recovered.status(message, "principal", task)
            self.assertEqual(result["result"], {**snapshot, "purpose": "screenshot"})
            scope = recovered.namespace(message, "principal")
            self.assertIsNone(recovered.store.discovery_screenshot(task, "other"))
            self.assertEqual(recovered.store.discovery_screenshot(task, scope), media)
            self.assertEqual(next(recovered.recoverable_discovery_replies())[0], task)
            recovered.store.finish_discovery_reply(task)
            self.assertIsNone(recovered.store.discovery_screenshot(task, scope))

    async def test_autonomous_reply_waits_for_separate_slices_and_current_revision(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        first = MessageEvent(room, Account(address, "owner"), "read", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        url = "https://www.bilibili.com/opus/1234"
        revision = [7]
        text = "谢谢你提供了这些细节"
        suggest = AsyncMock(return_value=text)
        publish = AsyncMock(return_value={"state": "succeeded"})
        candidate = {"comment_id": "25", "thread_root": "20", "trigger": "direct_reply",
                     "text": "我来补充一个细节", "truncated": False}
        proof = {"candidate": candidate, "notice": {"author": "46"}}
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(directory) / "task.db", lambda: runtime,
                                   lambda: {"global_features": {"webresearch": True}},
                                   public_text=lambda _: SimpleNamespace(suggest_reply=suggest),
                                   autonomous_comments=SimpleNamespace(revision=lambda: revision[0], submit_reply=publish))
            parent = tasks.submit(first, "owner", url)
            lease = tasks.store.claim(15)
            tasks.store.finish(lease, state="succeeded", document={
                "source": {"kind": "dynamic", "url": url}, "metadata": {"comment_target": {"oid": "81", "type": 11}},
            })
            sample = AsyncMock(return_value={"status": "sampled", "proofs": [proof]})
            with patch("fat_fish.external_platform.bili_reply_candidates.read_reply_candidates", sample):
                job = tasks.submit_reply_candidates(replace(first, message_id="auto-1"), "owner", parent, autonomous=True)
                await tasks.scheduler.executor.run_once()
                suggest.assert_not_awaited()
                await tasks.scheduler.executor.run_once()
                suggest.assert_awaited_once()
                publish.assert_not_awaited()
                revision[0] += 1
                await tasks.scheduler.executor.run_once()
                self.assertEqual(tasks.status(first, "owner", job)["result"], {"status": "revoked"})
                publish.assert_not_awaited()

                job = tasks.submit_reply_candidates(replace(first, message_id="auto-2"), "owner", parent, autonomous=True)
                await tasks.scheduler.executor.run_once()
                await tasks.scheduler.executor.run_once()
                await tasks.scheduler.executor.run_once()
                publish.assert_awaited_once()
                self.assertEqual(tasks.status(first, "owner", job)["result"], {"state": "succeeded"})
                self.assertEqual(publish.await_args.args[4:7], (proof, text, 8))

    async def test_account_reply_uses_chat_writer_and_does_not_dispatch_old_runtime_draft(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.external_platform.dsh_sessions import SessionScope
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "owner")
        message = MessageEvent(room, Account(address, "owner"), "source", 0, "")
        target = "https://www.bilibili.com/video/BV11TCgz8EFb"
        proof = {"target": target, "author": "42", "oid": "123", "comment_type": 1,
                 "notice": {"author": "44"}, "candidate": {"comment_id": "25", "thread_root": "20",
                                                            "trigger": "direct_reply", "text": "public context"}}
        send = AsyncMock(return_value={"state": "succeeded"})
        suggested = AsyncMock(return_value="采用已核验的公开内容。")
        service = SimpleNamespace(revision=lambda: 7, policy_revision=lambda: 7, target_allowed=lambda _: True,
                                  reply_recorded=lambda *_: False, submit_reply=send)
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(folder) / "task.db", lambda: None, lambda: {}, autonomous_comments=service,
                                   public_text=lambda source: SimpleNamespace(suggest_reply=suggested))
            tasks.store.authorizes_effect = lambda _: True
            lease = SimpleNamespace(task_id="task", payload={"account_reply": 7, "principal": "owner"}, checkpoint={
                "notices": [proof["notice"]], "reply_proof": proof, "reply_context": None, "reply_text": "old DSH draft",
            })
            scope = SessionScope("qq:fixture", "owner", room.storage_key, lease.task_id)
            previous = await tasks._account_reply_slice(lease, message, scope, lambda: True)
            self.assertEqual(previous.document["skipped"], {"reply_proposal_superseded": 1})
            send.assert_not_awaited()
            suggested.assert_not_awaited()
            del lease.checkpoint["reply_text"]
            self.assertFalse(tasks._slice_uses_dsh(lease.payload, lease.checkpoint, public_text=True))
            self.assertTrue(tasks._slice_uses_dsh({}, {"summary_evidence": {}}, public_text=True))
            fresh = await tasks._account_reply_slice(lease, message, scope, lambda: True)
            self.assertTrue(fresh.document["chat_core_draft"])
            suggested.assert_awaited_once()
            send.assert_not_awaited()
            lease.checkpoint = fresh.document
            done = await tasks._account_reply_slice(lease, message, scope, lambda: True)
            self.assertEqual(done.document, {"status": "done"})
            send.assert_awaited_once()
            self.assertEqual(send.await_args.args[5], "采用已核验的公开内容。")

    async def test_owned_post_comment_can_be_verified_during_a_write_pause_and_answered_once(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.external_platform.dsh_sessions import SessionScope
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        for target, comment_type in (
            ("https://www.bilibili.com/video/BV11TCgz8EFb", 1),
            ("https://www.bilibili.com/opus/1278682442032480294", 17),
        ):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                notice = {"author": "44", "time": 100}
                proof = {"target": target, "author": "42", "oid": "123", "comment_type": comment_type,
                         "public_title": "公开标题", "notice": notice, "candidate": {
                             "comment_id": "25", "thread_root": "25", "trigger": "owned_post_comment",
                             "text": "公开留言", "truncated": False,
                         }}
                live_revision = None
                send = AsyncMock(return_value={"state": "succeeded"})
                suggest = AsyncMock(return_value="谢谢你来留言。")
                classify = AsyncMock()
                service = SimpleNamespace(revision=lambda: live_revision, policy_revision=lambda: 7,
                                          target_allowed=lambda _: True, reply_recorded=lambda *_: False,
                                          submit_reply=send)
                tasks = OwnerReadTasks(Path(directory) / "task.db", lambda: None, lambda: {},
                                       autonomous_comments=service, mention_classifier=classify,
                                       public_text=lambda _: SimpleNamespace(suggest_reply=suggest))
                tasks.store.authorizes_effect = lambda _: True
                tasks.store.account_reply_poll_delay = lambda *_: 0
                lease = SimpleNamespace(task_id="task", payload={"account_reply": 7, "principal": "owner", "since": 90,
                                                                 "platform_account": "42"},
                                        checkpoint=None)
                scope = SessionScope("qq:fixture", "owner", "room", lease.task_id)
                module = "fat_fish.external_platform.bili_reply_candidates"
                with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), patch(
                    f"{module}.account_reply_notices", AsyncMock(return_value=[notice]),
                ) as poll, patch(f"{module}.verify_account_notice", AsyncMock(return_value=proof)) as verify, patch(
                    f"{module}.mention_admission_rejection", return_value=None,
                ):
                    for _ in range(3):
                        result = await tasks._account_reply_slice(lease, None, scope, lambda: True)
                        lease.checkpoint = result.document
                    poll.assert_awaited_once()
                    verify.assert_awaited_once_with(notice)
                    self.assertEqual(result.document["reason"], "reply_waiting_reconciliation")
                    self.assertEqual(result.document["notices"], [notice])
                    self.assertEqual(result.document["reply_proof"], proof)
                    self.assertGreater(result.resume_after, 0)
                    suggest.assert_not_awaited()
                    send.assert_not_awaited()
                    live_revision = 7
                    for _ in range(3):
                        result = await tasks._account_reply_slice(lease, None, scope, lambda: True)
                        lease.checkpoint = result.document
                    self.assertEqual(result.document, {"status": "done"})
                    classify.assert_not_awaited()
                    suggest.assert_awaited_once()
                    self.assertEqual(suggest.await_args.args[1],
                                     {**proof["candidate"], "public_title": "公开标题", "context": None})
                    send.assert_awaited_once()
                    self.assertEqual(send.await_args.args[2:7],
                                     (target, {"oid": "123", "comment_type": comment_type}, proof, "谢谢你来留言。", 7))

    async def test_account_mention_stops_before_model_when_public_subtitles_unavailable(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        service = SimpleNamespace(
            revision=lambda: 7, policy_revision=lambda: 7, target_allowed=lambda _: True, reply_recorded=lambda *_: False,
            submit_reply=AsyncMock(),
        )
        suggest = AsyncMock()
        classify = AsyncMock(return_value={"action": "read", "fields": ["subtitles"], "part": 1})
        proof = {"target": "https://www.bilibili.com/video/BV11TCgz8EFb", "author": "42",
                 "oid": "123", "comment_type": 1, "notice": {"author": "44"}, "candidate": {
                     "comment_id": "25", "trigger": "verified_mention", "truncated": False,
                     "text": "请根据这条视频实际读到的字幕，解释一下结尾为什么好笑。",
                 }}
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(directory) / "tasks.db", lambda: None, lambda: {},
                                   summarizer=SimpleNamespace(suggest_reply=suggest), autonomous_comments=service,
                                   mention_classifier=classify)
            tasks.store.authorizes_effect = lambda _: True
            lease = SimpleNamespace(payload={"account_reply": 7, "principal": "owner"}, checkpoint={
                "notices": [proof["notice"]], "reply_proof": proof, "skipped": {"notification_unverified": 1},
            })
            read = AsyncMock(return_value={"reason": "mention_evidence_unavailable", "unavailable": ["subtitles"]})
            with patch("fat_fish.external_platform.bili_reply_candidates.mention_actor_allowed", return_value=True), patch(
                "fat_fish.external_platform.bili_reply_candidates.read_mention_context", read,
            ):
                classified = await tasks._account_reply_slice(lease, None, None, lambda: True)
                self.assertEqual(classified.document["mention_intent"], classify.return_value)
                classify.assert_awaited_once_with(None, proof)
                read.assert_not_awaited()
                lease.checkpoint = classified.document
                result = await tasks._account_reply_slice(lease, None, None, lambda: True)

        self.assertEqual(result.document, {"status": "done", "skipped": {
            "notification_unverified": 1, "mention_evidence_unavailable": 1,
        }})
        self.assertIsNone(result.resume_after)
        read.assert_awaited_once()
        self.assertEqual(read.await_args.kwargs["intent"], classify.return_value)
        suggest.assert_not_awaited()
        service.submit_reply.assert_not_awaited()

    async def test_account_mention_keeps_ordinary_reply_separate_from_failed_classification(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        service = SimpleNamespace(revision=lambda: 7, policy_revision=lambda: 7, target_allowed=lambda _: True,
                                  reply_recorded=lambda *_: False, submit_reply=AsyncMock())
        model = AsyncMock()
        read_intent = {"action": "read", "fields": ["comments"], "part": 1}
        classify = AsyncMock(side_effect=[{"action": "ordinary"}, read_intent, TimeoutError()])
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            tasks = OwnerReadTasks(Path(directory) / "tasks.db", lambda: None, lambda: {},
                                   summarizer=SimpleNamespace(suggest_reply=model), autonomous_comments=service,
                                   mention_classifier=classify)
            tasks.store.authorizes_effect = lambda _: True
            notice = {"author": "44"}
            proof = {"target": url, "author": "42", "oid": "123", "comment_type": 1, "notice": notice,
                     "candidate": {"comment_id": "25", "trigger": "verified_mention", "truncated": False}}
            lease = SimpleNamespace(payload={"account_reply": 7, "principal": "owner"},
                                    checkpoint={"notices": [notice]})
            read = AsyncMock()
            with patch("fat_fish.external_platform.bili_reply_candidates.mention_actor_allowed", return_value=False), patch(
                "fat_fish.external_platform.bili_reply_candidates.read_mention_context", read,
            ):
                for comment_id, text, expected in (
                    ("25", "你好呀", {"action": "ordinary"}),
                    ("26", "它底下那句最戳你的是哪条？", {"action": "ordinary"}),
                    ("27", "评论区反应最意外的是哪一条？", None),
                ):
                    lease.checkpoint = {"notices": [notice], "reply_proof": {
                        **proof, "candidate": {**proof["candidate"], "comment_id": comment_id, "text": text}}}
                    result = await tasks._account_reply_slice(lease, None, None, lambda: True)
                    if expected is not None:
                        self.assertEqual(result.document["mention_intent"], expected)
                        lease.checkpoint = result.document
                        context = await tasks._account_reply_slice(lease, None, None, lambda: True)
                        self.assertIsNone(context.document["reply_context"])
                    else:
                        self.assertEqual(result.document, {"status": "done", "skipped": {
                            "mention_classification_unavailable": 1,
                        }})
                        self.assertIsNone(result.resume_after)
        self.assertEqual([call.args[1]["candidate"]["comment_id"] for call in classify.await_args_list], ["25", "26", "27"])
        read.assert_not_awaited()
        model.assert_not_awaited()
        service.submit_reply.assert_not_awaited()

    async def test_old_explicit_mention_proposal_requires_classification_evidence_and_current_scope(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        coords = {"oid": "123", "comment_type": 1}
        incoming = {"candidate": {"comment_id": "25", "trigger": "verified_mention", "truncated": False,
                                 "text": "它底下哪句让你停了一下？"}, "notice": {"author": "44"}}
        source = {"target": url, "author": "42", **coords}
        service = SimpleNamespace(revision=lambda: 7, target_allowed=lambda author: author == "42",
                                  submit_reply=AsyncMock(return_value={"state": "succeeded"}))
        model = AsyncMock(return_value="这句转折像是包袱的尾巴。")
        classify = AsyncMock(return_value={"action": "read", "fields": ["comments"], "part": 1})
        read = AsyncMock(return_value={"kind": "video", "text": "匿名回读热评。", "coverage": "public_comment_sample"})
        lease = SimpleNamespace(
            payload={"reply_auto_revision": 7, "principal": "owner", "target": url, "reply_candidates": coords},
            checkpoint={"proof": incoming, "proposal": "旧提案不能直接写入"},
        )
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"FFA_BILI_BOT_UID": "42"},
        ), patch("fat_fish.external_platform.bili_reply_candidates.mention_actor_allowed", return_value=True,
        ) as admission, patch("fat_fish.external_platform.bili_reply_candidates.read_mention_context", read), patch(
            "fat_fish.external_platform.bili_reply_candidates.verified_public_reply_source", AsyncMock(return_value=source),
        ) as verify:
            tasks = OwnerReadTasks(Path(directory) / "tasks.db", lambda: None, lambda: {},
                                   summarizer=SimpleNamespace(suggest_reply=model), autonomous_comments=service,
                                   mention_classifier=classify)
            tasks.store.authorizes_effect = lambda _: True
            first = await tasks._autonomous_reply_slice(lease, None, None, lambda: True)
            self.assertNotIn("proposal", first.document)
            verify.assert_awaited_once_with(url, **coords)
            lease.checkpoint = first.document
            second = await tasks._autonomous_reply_slice(lease, None, None, lambda: True)
            self.assertEqual(second.document["mention_context"], read.return_value)
            lease.checkpoint = second.document
            draft = await tasks._autonomous_reply_slice(lease, None, None, lambda: True)
            self.assertEqual(draft.document["proposal"], model.return_value)
            service.submit_reply.assert_not_awaited()
            lease.checkpoint = draft.document
            admission.return_value = False
            outcome = await tasks._autonomous_reply_slice(lease, None, None, lambda: True)
            self.assertEqual(outcome.document, {"status": "revoked"})
            service.submit_reply.assert_not_awaited()
            admission.return_value = True
            outcome = await tasks._autonomous_reply_slice(lease, None, None, lambda: True)
            self.assertEqual(outcome.document, {"state": "succeeded"})
        classify.assert_awaited_once_with(None, {**incoming, **source})
        self.assertEqual(read.await_args.kwargs["intent"], classify.return_value)
        self.assertEqual(service.submit_reply.await_args.args[4:6], ({**incoming, **source}, model.return_value))

    async def test_retired_reply_watch_cannot_fetch_or_send_queued_proposals(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks
        from fat_fish.tasks.reply_watch import configure_reply_watch, enqueue_reply_watch

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "1", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        settings = lambda: {"global_features": {"webresearch": True}}
        suggest = AsyncMock(return_value="谢谢你的细节补充")
        send = AsyncMock(return_value={"state": "succeeded"})
        revision = [4]
        operator = SimpleNamespace(revision=lambda: revision[0], submit_reply=send)
        now = [30]
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            def setup():
                tasks = OwnerReadTasks(Path(root) / "tasks.db", lambda: runtime, settings,
                                       summarizer=SimpleNamespace(suggest_reply=suggest), autonomous_comments=operator)
                tasks.store.clock = lambda: now[0]
                return tasks

            tasks = setup()
            parents = []
            for ident in ("1234", "1235"):
                target = "https://www.bilibili.com/opus/" + ident
                parent = tasks.submit(replace(event, message_id=ident), "owner", target)
                lease = tasks.store.claim(10)
                tasks.store.finish(lease, state="succeeded", document={
                    "source": {"kind": "dynamic", "url": target},
                    "metadata": {"comment_target": {"oid": ident, "type": 11}},
                })
                parents.append(parent)
            args = ("on", "UTC", "00:01", "01:00", "1970-01-02T00:00:00+00:00", *parents)
            configure_reply_watch(tasks, event, "owner", args)
            self.assertFalse(enqueue_reply_watch(tasks))
            now[0] = 60
            self.assertTrue(enqueue_reply_watch(tasks))
            restarted = setup()
            self.assertFalse(enqueue_reply_watch(restarted))

            read = AsyncMock()
            with patch("fat_fish.external_platform.bili_reply_candidates.read_reply_candidates", read):
                now[0] = 300
                self.assertTrue(await restarted.scheduler.executor.run_once())
                read.assert_not_awaited()
                suggest.assert_not_awaited()
                send.assert_not_awaited()

    async def test_exploration_proposes_one_current_action_and_cannot_dispatch_after_revocation(self):
        import json
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "action-0", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        settings = {"global_features": {"webresearch": True},
                    "external_interests": {"bot": {"42": {"enabled": True, "revision": 1, "topics": {"铁路": {}}}}}}
        url = "https://www.bilibili.com/opus/5656"
        evidence = {"status": "complete", "authentication": "anonymous", "text": "铁路公益服务补充了出行信息",
                    "source": {"kind": "dynamic", "native_id": "5656", "url": url},
                    "metadata": {"author_id": "99", "comment_target": {"oid": "84", "type": 11}}}
        proposal = AsyncMock(return_value={"action": "like", "text": "内容清楚说明铁路服务"})
        summarizer = SimpleNamespace(choose=AsyncMock(), summarize=AsyncMock(return_value={"status": "generated"}))
        revision = [7]
        like = AsyncMock(return_value={"status": "succeeded"})
        comment = AsyncMock()
        likes = SimpleNamespace(revision=lambda *_: revision[0], submit=like)
        comments = SimpleNamespace(revision=lambda: 7, submit=comment)
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), patch(
            "fat_fish.tasks.owner_reads.bilibili_read.read_target", AsyncMock(return_value=json.dumps(evidence)),
        ):
            tasks = OwnerReadTasks(Path(root) / "queue.db", lambda: runtime, lambda: settings,
                                   summarizer=summarizer, autonomous_comments=comments, autonomous_likes=likes,
                                   public_text=lambda _: SimpleNamespace(suggest_engagement=proposal))
            first = tasks.submit_exploration(event, "owner", url)
            for _ in range(4):
                self.assertTrue(await tasks.scheduler.executor.run_once())
            proposal.assert_awaited_once()
            self.assertEqual(proposal.await_args.args[2:4], ("铁路", ("like", "comment")))
            self.assertTrue(proposal.await_args.args[0].task.endswith(":engagement"))
            like.assert_not_awaited()
            comment.assert_not_awaited()
            revision[0] = None
            self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(event, "owner", first)["result"]["interaction"], {"state": "revoked"})
            like.assert_not_awaited()
            comment.assert_not_awaited()

            revision[0] = 9
            other = "https://www.bilibili.com/opus/1235"
            read = json.loads(json.dumps(evidence).replace(url, other))
            read["source"]["native_id"] = "1235"
            second = tasks.submit_exploration(replace(event, message_id="action-1"), "owner", other)
            with patch("fat_fish.tasks.owner_reads.bilibili_read.read_target", return_value=json.dumps(read)):
                for _ in range(5):
                    self.assertTrue(await tasks.scheduler.executor.run_once())
            self.assertEqual(tasks.status(event, "owner", second)["result"]["interaction"],
                             {"action": "like", "state": "succeeded"})
            like.assert_awaited_once()
            comment.assert_not_awaited()

    async def test_autonomous_favorite_fences_full_evidence_folder_and_remote_receipt(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.external_platform.autonomous_favorites import AutonomousFavorites
        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission

        url = "https://www.bilibili.com/video/BV1FAke00000"
        evidence = {"source": {"url": url, "kind": "video"}, "status": "complete", "authentication": "anonymous",
                    "origin": "bot_exploration", "text": "专业列车设施演示", "metadata": {"aid": "80"}}
        bot_owner = Admission(authenticated=True, owner=True)
        settings = {"FFA_BILI_BOT_UID": "42", "FFA_BILI_FAVORITE_FOLDER_ID": "43",
                    "FFA_BILI_ENABLE_FAVORITE_PUBLICATION": "1"}
        submitted = []

        async def platform_add(intent, check):
            check()
            submitted.append((intent.aid, intent.folder))
            return "submitted"

        publisher = SimpleNamespace(account="42", add=platform_add,
            membership=AsyncMock(return_value={"status": "unavailable"}))
        metadata = {**evidence, "status": "partial"}
        read = AsyncMock(return_value=json.dumps(metadata))
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", settings), patch(
            "fat_fish.external_platform.autonomous_favorites.read_target", read,
        ), patch("fat_fish.external_platform.autonomous_favorites.WhaleFavoritePublisher", return_value=publisher):
            policy = InteractionSettings(Path(root) / "policy.db")
            favorites = AutonomousFavorites(Path(root) / "operations.db", policy)
            self.assertIsNone(favorites.revision("owner", evidence))
            policy.apply(bot_owner, True)
            self.assertIsNone(favorites.revision("owner", metadata))
            self.assertIsNone(favorites.revision("owner", {**evidence, "authentication": "verified_bot"}))
            scope = favorites.revision("owner", evidence)
            with patch.dict("os.environ", {"FFA_BILI_FAVORITE_FOLDER_ID": "44"}):
                result = await favorites.submit("owner", "t", evidence, "后续可复习设施示例", scope, lambda: True)
            self.assertEqual(result["status"], "revoked")
            read.assert_not_awaited()
            result = await favorites.submit("owner", "t", evidence, "后续可复习设施示例", scope, lambda: True)
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(submitted, [("80", "43")])
            read.assert_awaited_once_with(url, public_only=True)
            self.assertIsNone(favorites.revision("owner", evidence))
            repeated = await favorites.submit("owner", "t", evidence, "后续可复习设施示例", scope, lambda: True)
            self.assertEqual(repeated["status"], "not_claimed")
            self.assertEqual(submitted, [("80", "43")])

    async def test_dynamic_like_target_requires_anonymous_dynamic_detail(self):
        from unittest.mock import patch
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        tasks = object.__new__(OwnerReadTasks)
        target = "https://www.bilibili.com/opus/5656"
        row = {"source": {"url": target, "native_id": "5656", "kind": "dynamic"},
               "status": "partial", "authentication": "verified_bot", "metadata": {"type": "DYNAMIC_TYPE_WORD"}}
        with patch.object(tasks, "status", return_value={"state": "succeeded", "result": row}):
            with self.assertRaises(ValueError):
                tasks.verified_public_dynamic_target(object(), "owner", "task")
            row["authentication"] = "anonymous"
            self.assertEqual(tasks.verified_public_dynamic_target(object(), "owner", "task").dynamic_id, "5656")

    async def test_scheduled_exploration_is_once_per_day_and_revision_bound(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        address = ProviderId("qq", "fixture")
        room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
        event = MessageEvent(room, Account(address, "owner"), "3", 0, "")
        runtime = SimpleNamespace(authorize=lambda _: SimpleNamespace(role=Role.OWNER, principal_id="owner"))
        config = {"global_features": {"webresearch": True}, "external_interests": {
            "bot": {"42": {"enabled": True, "revision": 4, "topics": {"公共主题": {}}}},
            "user": {"owner": {"enabled": True, "revision": 6, "topics": {"另一主题": {}, "我的住址": {}}}},
        }}
        now = [35]
        args = ("on", "UTC", "00:01", "01:00", "1970-01-03T00:00:00+00:00")
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}):
            path = Path(root) / "task.db"

            def instance():
                obj = OwnerReadTasks(path, lambda: runtime, lambda: config,
                                     summarizer=SimpleNamespace(choose=AsyncMock()))
                obj.store.clock = lambda: now[0]
                return obj

            unconfigured = OwnerReadTasks(path, lambda: runtime, lambda: config)
            with self.assertRaisesRegex(ValueError, "DSH exploration runtime"):
                unconfigured.configure_schedule(event, "owner", args)
            self.assertIsNone(unconfigured.configure_schedule(event, "owner", ()))

            first = instance()
            default = first.configure_schedule(event, "owner", args)["config"]
            self.assertEqual((default["quota"], default["videos_per_run"]), (1, 3))
            owner = first.configure_schedule(event, "owner", args, kind="owner")["config"]
            self.assertEqual((owner["quota"], owner["videos_per_run"]), (2, 3))
            held = first.configure_schedule(event, "owner", ("off",), kind="owner")
            self.assertFalse(held["enabled"])
            self.assertEqual(held["config"], owner)
            self.assertTrue(first.configure_schedule(event, "owner", ())["enabled"])
            expanded = first.configure_schedule(event, "owner", (*args, "2", "6"))["config"]
            self.assertEqual(expanded["videos_per_run"], 6)
            with self.assertRaises(ValueError):
                first.configure_schedule(event, "owner", (*args, "2", "7"))
            args = (*args, "1", "2")
            first.configure_schedule(event, "owner", args)
            with patch.object(first, "_enqueue", return_value="fixture") as submit:
                first.submit_exploration(event, "owner")
                self.assertEqual(submit.call_args.kwargs["exploration"]["videos_per_run"], 2)
                first.submit_exploration(event, "owner", "https://www.bilibili.com/video/BV11TCgz8EFb",
                                         deliver_on_complete=True)
                manual = submit.call_args.kwargs["exploration"]
                self.assertEqual(manual["videos_per_run"], 1)
                self.assertTrue(manual["deliver_on_complete"])
                self.assertEqual((manual["kind"], manual["topic"]), ("owner", "另一主题"))
                self.assertNotIn("schedule", manual)
            self.assertFalse(first.enqueue_due_exploration())
            from fat_fish.tasks.activity_window import due_slot
            from datetime import datetime, timezone

            now[0] = next(t for t in range(60, 3600)
                          if due_slot("42", datetime.fromtimestamp(t, timezone.utc), "00:01", "01:00", 1, t))
            with patch.object(first.store, "admit_exploration_day",
                              wraps=first.store.admit_exploration_day) as admit:
                self.assertTrue(first.enqueue_due_exploration())
                self.assertEqual(admit.call_args.args[4]["exploration"]["videos_per_run"], 2)
            restarted = instance()
            self.assertFalse(restarted.enqueue_due_exploration())
            restarted.configure_schedule(event, "owner", args)
            self.assertFalse(restarted.enqueue_due_exploration())
            with patch("fat_fish.tasks.owner_reads.discover_videos", AsyncMock()) as search:
                self.assertTrue(await restarted.scheduler.executor.run_once())
                search.assert_not_awaited()
            now[0] = next(t for t in range(86460, 90000)
                          if due_slot("42", datetime.fromtimestamp(t, timezone.utc), "00:01", "01:00", 1, t))
            self.assertTrue(restarted.enqueue_due_exploration())
            restarted.configure_schedule(event, "owner", ("off",))
            self.assertFalse(restarted.enqueue_due_exploration())


class ScheduledRecommendationTests(unittest.IsolatedAsyncioTestCase):
    async def test_push_requires_origination_consent_and_reserves_unknown_delivery(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.tasks.owner_reads import OwnerReadTasks
        from fat_fish.tasks.recommendations import ScheduledRecommendations

        target = "https://www.bilibili.com/video/BV1xx411c7mD"
        plan = ("on", "UTC", "12:00", "14:00", "2026-12-08T12:00:00+00:00")
        config = {"external_interests": {"user": {"principal": {
            "enabled": True, "revision": 3, "topics": {"动画小剧场": {}}
        }}}}
        proof = SimpleNamespace(memory_id="memo", event_id="evt", revision=1, card_id="card", card_version=2,
                                synopsis="主角通过公开字幕讲述第一次探险。")

        for case in ("success", "lark_success", "revoked", "last_mile_revoked", "unknown"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder, patch.dict(
                    "os.environ", {"FFA_BILI_BOT_UID": "42"}):
                address = ProviderId("lark" if case == "lark_success" else "qq", "fixture")
                sender = Account(address, "owner")
                room = Conversation(address, "bot", ChatKind.PRIVATE, "owner", "default")
                message = MessageEvent(room, sender, "enable", 0, "")
                current = True
                stamp = datetime(2026, 12, 7, 11, 59, tzinfo=timezone.utc).timestamp()
                provider = SimpleNamespace(bot="bot", capabilities={Capability.PUSH},
                                           observed_private_rooms=lambda account: (room,) if account == sender else ())
                async def send(actor, destination, outgoing, token, *, proactive, recheck):
                    nonlocal current
                    self.assertEqual((actor, destination), (sender, room))
                    if case == "last_mile_revoked":
                        current = False
                        self.assertFalse(recheck())
                        raise PermissionError("Fixture revoked before send")
                    self.assertTrue(proactive and recheck())
                    self.assertIn(target, outgoing.text)
                    self.assertIn("主角通过公开字幕讲述第一次探险。", outgoing.text)
                    if case == "unknown":
                        raise ConnectionError("fixture uncertain")
                    return True

                runtime = SimpleNamespace(
                    authorize=lambda _: SimpleNamespace(principal_id="principal"),
                    identities=SimpleNamespace(principal_id=lambda _: "principal"),
                    connections={address: SimpleNamespace(enabled=True, provider=provider)},
                    send=AsyncMock(side_effect=send), ready_for_push=AsyncMock(return_value=True),
                    outbound_state=lambda *_: "retryable",
                )
                bridge = SimpleNamespace(
                    runtime=SimpleNamespace(evidence_active=AsyncMock(return_value=True),
                                            evidence_active_now=lambda _: True),
                    recommend_read_experiences=AsyncMock(return_value=[(target, "动画小剧场", proof)]),
                )
                tasks = OwnerReadTasks(Path(folder) / "tasks.db", lambda: runtime, lambda: config)
                tasks.store.clock = lambda: stamp
                delivery = ScheduledRecommendations(tasks, bridge, lambda *_: current)
                tasks.recommendations = delivery
                delivery.configure(message, "principal", plan)
                delivery.enqueue()
                self.assertFalse(await tasks.scheduler.executor.run_once())
                stamp += 120
                delivery.enqueue()
                current = case != "revoked"
                self.assertTrue(await tasks.scheduler.executor.run_once())
                if case == "revoked":
                    runtime.send.assert_not_awaited()
                    self.assertFalse(tasks.store.recommendation_day_reserved("principal", "2026-12-07"))
                    continue
                runtime.send.assert_awaited_once()
                if case == "last_mile_revoked":
                    self.assertFalse(tasks.store.recommendation_day_reserved("principal", "2026-12-07"))
                    continue
                bridge.recommend_read_experiences.assert_awaited_once_with(
                    "42", ("动画小剧场",), excluded_targets=(),
                )
                token = runtime.send.await_args.args[3].split(":")[-1]
                offer = tasks.store.share_offer(token, "principal")
                self.assertEqual(offer["target"] if offer else None, None if case == "unknown" else target)
                self.assertTrue(tasks.store.recommendation_day_reserved("principal", "2026-12-07"))
                self.assertIsNone(tasks.store.claim_recommendation("principal", target))
                self.assertIsNone(tasks.store.claim_recommendation("principal", "other", "2026-12-08"))
                delivery.configure(message, "principal", plan)
                delivery.enqueue()
                self.assertTrue(await tasks.scheduler.executor.run_once())
                runtime.send.assert_awaited_once()


class ReadCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_durable_cancel_interrupts_running_handler_but_holds_slot_through_cleanup(self):
        import asyncio
        from fat_fish.tasks.executor import ReadExecutor

        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(Path(root) / "queue.db")
            expires = store.clock() + 60
            task_id = store.submit("owner", "run", {}, priority=1, expires=expires)
            other = store.submit("owner", "next", {}, priority=2, expires=expires)
            started = asyncio.Event()
            cleanup = asyncio.Event()
            stopped = asyncio.Event()

            async def handler(lease):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup.set()
                    await stopped.wait()

            runner = asyncio.create_task(ReadExecutor(store, handler, timeout=20).run_once())
            try:
                await asyncio.wait_for(started.wait(), 3)
                self.assertTrue(store.cancel("owner", task_id))
                await asyncio.wait_for(cleanup.wait(), 3)
                self.assertIsNone(store.claim(2))
            finally:
                stopped.set()
                await runner
            self.assertEqual(store.status("owner", task_id), {"state": "cancelled", "result": None})
            self.assertEqual(store.claim(2).task_id, other)
