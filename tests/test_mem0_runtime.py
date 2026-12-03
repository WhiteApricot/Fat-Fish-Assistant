import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest

from fat_fish.memory.runtime import MemoryRuntime, Scope, SourceEvent


class FaultBackend:
    def __init__(self):
        self.points = {}
        self.messages = {}
        self.failed_once = False
        self.extracting = threading.Event()
        self.resume = threading.Event()
        self.calls = []

    def checkpoint(self, namespace):
        return list(self.messages.get(namespace, []))

    def add(self, messages, namespace, operation_id, *, infer=True):
        text = messages[0]["content"]
        self.calls.append(operation_id)
        self.messages.setdefault(namespace, []).append(text)
        point = {"id": operation_id, "memory": text}
        self.points[operation_id] = (namespace, point)
        if text == "partial" and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("injected")
        if text == "slow":
            self.extracting.set()
            if not self.resume.wait(3):
                raise RuntimeError("test timed out")
        return [point]

    def scan(self, namespace, operation_id=None):
        return [p for key, (scope, p) in self.points.items()
                if scope == namespace and (operation_id is None or operation_id == key)]

    def search(self, query, namespace, limit):
        return self.scan(namespace)[:limit]

    def delete(self, memory_id, namespace):
        del self.points[memory_id]

    def rollback(self, namespace, operation_id, checkpoint):
        self.points.pop(operation_id, None)
        self.messages[namespace] = checkpoint

    def clear_context(self, namespace):
        self.messages[namespace] = []

    def close(self):
        pass


class MemoryRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = FaultBackend()
        self.runtime = MemoryRuntime(Path(self.temp.name) / "runtime.sqlite", lambda: self.backend)
        self.scope = Scope("tenant", "bot", "private", "principal")
        await self.runtime.start()

    async def asyncTearDown(self):
        self.backend.resume.set()
        await self.runtime.close()
        self.temp.cleanup()

    async def evidence(self, text):
        for _ in range(100):
            rows = await self.runtime.recall("query", (self.scope,))
            if any(row.text == text for row in rows):
                return rows
            await asyncio.sleep(.025)
        self.fail(f"Memory not published: {text}")

    async def test_keyword_search_excludes_irrelevant_vector_hits(self):
        text = "已阅读公开网页：IANA 保留域名"
        self.assertEqual(await self.runtime.submit(
            SourceEvent("keyword", self.scope, text, "principal")), "accepted")
        await self.evidence(text)
        matches = await self.runtime.recall("iana 域名", (self.scope,), require_keywords=True)
        self.assertEqual([item.text for item in matches], [text])
        self.assertEqual(await self.runtime.recall("聪明", (self.scope,), require_keywords=True), [])

    async def test_partial_recovery_and_event_idempotency(self):
        event = SourceEvent("event", self.scope, "partial", "principal")
        self.assertEqual(await self.runtime.submit(event), "accepted")
        self.assertEqual(await self.runtime.submit(event), "duplicate")
        await self.evidence("partial")
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual(len(set(self.backend.calls)), 1)
        self.assertEqual(self.backend.messages[self.scope.namespace], ["partial"])

    async def test_slow_add_does_not_block_recall_and_erase_fences_late_write(self):
        await self.runtime.submit(SourceEvent("first", self.scope, "normal", "principal"))
        known = await self.evidence("normal")
        await self.runtime.submit(SourceEvent("second", self.scope, "slow", "principal"))
        self.assertTrue(await asyncio.to_thread(self.backend.extracting.wait, 2))
        rows = await self.runtime.recall("query", (self.scope,))
        self.assertEqual([item.text for item in rows], ["normal"])
        await self.runtime.erase(self.scope, "second")
        self.assertFalse(await self.runtime.evidence_active(known))
        self.backend.resume.set()
        await asyncio.sleep(.1)
        self.assertEqual([item.text for item in await self.runtime.recall("query", (self.scope,))], ["normal"])
        self.assertEqual(await self.runtime.submit(SourceEvent("second", self.scope, "slow", "principal")), "denied")

    async def test_restart_republishes_durable_receipt_without_reextracting(self):
        await self.runtime.close()
        event = SourceEvent("receipted", self.scope, "durable", "principal")
        self.assertEqual(self.runtime._submit(event), "accepted")
        _, row = self.runtime._next()
        self.runtime._persist(row, [])
        operation = row["operation"]
        self.backend.add([{"role": "user", "content": "durable"}], self.scope.namespace, operation)
        with self.runtime._db(True) as db:
            db.execute("UPDATE job SET state='receipt',receipt=? WHERE operation=?",
                       (json.dumps([[operation], [operation]]), operation))
        await self.runtime.start()
        await self.evidence("durable")
        self.assertEqual(self.backend.calls, [operation])

    async def test_source_authorization_changes_fence_late_writes_and_reads(self):
        allowed = {"source"}
        self.runtime.authorize_source = lambda ref, principal: ref in allowed and principal == "principal"
        await self.runtime.submit(SourceEvent("first", self.scope, "original", "principal",
                                              authorization_ref="source"))
        old = await self.evidence("original")
        await self.runtime.submit(SourceEvent("second", self.scope, "slow", "principal",
                                              authorization_ref="source"))
        self.assertTrue(await asyncio.to_thread(self.backend.extracting.wait, 2))
        allowed.clear()
        self.assertFalse(await self.runtime.evidence_active(old))
        self.assertEqual(await self.runtime.recall("q", (self.scope,)), [])
        self.backend.resume.set()
        for _ in range(100):
            if len(self.backend.points) == 1:
                break
            await asyncio.sleep(.02)
        self.assertEqual(len(self.backend.points), 1)

    async def test_correction_publishes_replacement_before_retiring_old_memory(self):
        await self.runtime.submit(SourceEvent("first", self.scope, "original", "principal"))
        old = (await self.evidence("original"))[0]
        self.assertEqual(await self.runtime.correct(self.scope, old.memory_id, SourceEvent(
            "other", self.scope, "misattributed", "intruder", role="confirmed", source_ref="cmd-2")), "denied")
        replacement = SourceEvent("corrected", self.scope, "slow", "principal", role="confirmed",
                                  source_ref="cmd-1")
        self.assertEqual(await self.runtime.correct(self.scope, old.memory_id, replacement), "accepted")
        self.assertTrue(await asyncio.to_thread(self.backend.extracting.wait, 2))
        self.assertTrue(await self.runtime.evidence_active([old]))
        self.assertEqual([r.text for r in await self.runtime.recall("q", (self.scope,))], ["original"])
        self.backend.resume.set()
        rows = await self.evidence("slow")
        self.assertEqual([(row.text, row.source_ref, row.direct) for row in rows], [("slow", "cmd-1", True)])
        self.assertFalse(await self.runtime.evidence_active([old]))
        self.assertEqual(await self.runtime.correct(self.scope, old.memory_id, replacement), "duplicate")

    async def test_public_and_work_only_recalled_under_current_verified_grants(self):
        scopes = (Scope("tenant", "bot", "public", "channel"),
                  Scope("tenant", "bot", "work", "project"))
        for scope, kind in zip(scopes, ("public_activity", "work")):
            self.assertEqual(await self.runtime.submit(SourceEvent(
                kind, scope, kind, "source-principal", source_kind=kind, source_ref=kind)), "accepted")
        scope = scopes[0]
        owner = lambda actor, target: actor == "authorized-owner" and target in scopes
        with self.assertRaises(PermissionError):
            await self.runtime.set_grant(scope, "untrusted", "principal", allowed=True, authorize=owner)
        for scope in scopes:
            await self.runtime.set_grant(scope, "authorized-owner", "principal", allowed=True, authorize=owner)
        for _ in range(100):
            rows = await self.runtime.recall("query", (self.scope,), principal="principal", purpose="private_chat")
            if len(rows) == 2:
                break
            await asyncio.sleep(.02)
        self.assertEqual({row.source_kind for row in rows}, {"public_activity", "work"})
        self.assertTrue(await self.runtime.evidence_active(rows))
        await self.runtime.set_grant(scopes[0], "authorized-owner", "principal", allowed=False, authorize=owner)
        self.assertFalse(await self.runtime.evidence_active(rows))
        rows = await self.runtime.recall("query", (self.scope,), principal="principal", purpose="private_chat")
        self.assertEqual([row.source_kind for row in rows], ["work"])
        self.assertEqual(await self.runtime.recall("query", (self.scope,), principal="another", purpose="private_chat"), [])
        self.assertEqual(await self.runtime.recall("query", (self.scope,), principal="principal", purpose="group_chat"), [])

    async def test_groups_opt_in_and_untrusted_roles_are_rejected(self):
        group = Scope("tenant", "bot", "group", "group")
        event = SourceEvent("group-event", group, "group memory", "principal")
        self.assertFalse(await self.runtime.enabled(group))
        self.assertEqual(await self.runtime.submit(event), "denied")
        await self.runtime.set_enabled(group, True)
        self.assertEqual(await self.runtime.submit(event), "accepted")
        for role in ("assistant", "quoted", "tool", "system"):
            self.assertEqual(await self.runtime.submit(
                SourceEvent("untrusted", self.scope, "guess", "principal", role=role)), "denied")
        self.assertEqual(await self.runtime.submit(
            SourceEvent("mismatch", self.scope, "user assertion", "other")), "denied")
        await self.runtime.submit(SourceEvent("group-event2", group, "same words", "other"))
        for _ in range(100):
            rows = await self.runtime.recall("query", (group,))
            if len(rows) == 2:
                break
            await asyncio.sleep(.02)
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0].speaker, rows[1].speaker)
        for row in rows:
            self.assertEqual(json.loads(row.text)["speaker"], row.speaker)
        self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])


if __name__ == "__main__":
    unittest.main()
