import asyncio
from unittest.mock import patch
import json
from pathlib import Path
import tempfile
import sqlite3
import threading
import unittest

from fat_fish.memory.runtime import ContentCard, MemoryRuntime, Scope, SourceEvent


class FaultBackend:
    def __init__(self):
        self.points = {}
        self.failed_once = False
        self.extracting = threading.Event()
        self.resume = threading.Event()
        self.calls = []

    def add(self, messages, namespace, operation_id, *, infer=True, metadata=None, expiration_date=None):
        text = messages[0]["content"]
        self.calls.append(operation_id)
        point = {"id": operation_id, "memory": text}
        if metadata is not None:
            point.update(metadata=metadata, expiration_date=expiration_date)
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

    def search_keywords(self, query, namespace, limit):
        return self.search(query, namespace, limit)

    def delete(self, memory_id, namespace):
        row = self.points.get(memory_id)
        if row is None or row[0] != namespace:
            return False
        del self.points[memory_id]
        return True

    def clear_context(self, namespace):
        pass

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

    async def test_cutover_rejects_old_and_undated_sources_across_restart(self):
        path = Path(self.temp.name) / "cutover.sqlite"
        cutover = 1_800_000_000.0
        runtime = MemoryRuntime(path, lambda: self.backend, cutover_at=cutover)
        await runtime.start()
        try:
            old = SourceEvent("old", self.scope, "Old reading", "principal", occurred_at=cutover - 1)
            undated = SourceEvent("undated", self.scope, "Unknown date", "principal")
            current = SourceEvent("new", self.scope, "New reading", "principal", occurred_at=cutover)
            self.assertEqual(await runtime.submit(old), "denied")
            self.assertEqual(await runtime.submit(undated), "denied")
            self.assertEqual(await runtime.submit(current), "accepted")
        finally:
            await runtime.close()
        runtime = MemoryRuntime(path, lambda: self.backend, cutover_at=cutover)
        await runtime.start()
        try:
            self.assertEqual(await runtime.submit(old), "denied")
            self.assertEqual(await runtime.submit(current), "duplicate")
            with runtime._db() as db:
                events = db.execute("SELECT event FROM job").fetchall()
            self.assertEqual([row["event"] for row in events], ["new"])
        finally:
            await runtime.close()

    async def test_policy_read_retries_transient_locks_without_assuming_access(self):
        read = self.runtime._db
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_RECOVERY
        with patch.object(self.runtime, "_db", side_effect=[busy, read()]):
            self.assertTrue(await self.runtime.enabled(self.scope))
        with patch.object(self.runtime, "_db", side_effect=busy) as blocked:
            with self.assertRaises(sqlite3.OperationalError):
                await self.runtime.enabled(self.scope)
            self.assertEqual(blocked.call_count, 3)
        with patch.object(self.runtime, "_db", side_effect=sqlite3.OperationalError("schema")) as broken:
            with self.assertRaises(sqlite3.OperationalError):
                await self.runtime.enabled(self.scope)
            broken.assert_called_once()

    async def test_public_card_snapshot_retries_only_sqlite_locks(self):
        from contextlib import contextmanager

        scope = Scope("tenant", "bot", "public", "public-bot")
        runtime = MemoryRuntime(Path(self.temp.name) / "snapshot.sqlite", lambda: self.backend)
        runtime._init()
        runtime.backend = self.backend
        original = runtime._db
        failures = iter((sqlite3.SQLITE_BUSY_RECOVERY, sqlite3.SQLITE_LOCKED))

        @contextmanager
        def transient():
            failure = next(failures, None)
            if failure is not None:
                error = sqlite3.OperationalError("injected contention")
                error.sqlite_errorcode = failure
                raise error
            with original() as db:
                yield db

        with patch.object(runtime, "_db", transient):
            self.assertEqual(await runtime.daily_read_cards(scope, 1, 2), ())
        self.assertEqual(await runtime.recommendable_cards(scope, ("topic",)), ())

        @contextmanager
        def broken():
            error = sqlite3.OperationalError("storage I/O failed")
            error.sqlite_errorcode = sqlite3.SQLITE_IOERR
            raise error
            yield

        with patch.object(runtime, "_db", broken):
            with self.assertRaisesRegex(sqlite3.OperationalError, "storage I/O failed"):
                await runtime.recommendable_cards(scope, ("topic",))

    async def test_recommendation_ranking_skips_delivered_and_unknown_for_exact_recipient(self):
        from fat_fish.tasks.store import TaskStore

        cards = Scope("tenant", "bot", "public", "public-bot")
        self.runtime.authorize_source = lambda ref, principal: ref == "verified" and principal == "public-bot"
        self.runtime.top_k = 2
        sources = [f"https://www.bilibili.com/opus/{value}" for value in ("101", "102", "103")]
        topics = ("动画", "科普", "有效")
        for url, summary in zip(sources, ("动画 科普 有效", "动画 科普", "动画 新鲜")):
            event = SourceEvent(url, cards, summary, "public-bot", source_kind="content_read",
                                role="confirmed", source_ref=url, delivery_ref=url,
                                authorization_ref="verified", card=ContentCard("阅读材料", summary, url))
            self.assertEqual(await self.runtime.submit(event), "accepted")
        for _ in range(100):
            if await self.runtime.recommendable_cards(cards, ("新鲜",)):
                break
            await asyncio.sleep(.025)
        else:
            self.fail("Public reading card was not committed")

        first = await self.runtime.recommendable_cards(cards, topics)
        self.assertEqual(tuple(item.source_ref for item in first), tuple(sources[:2]))
        exact = (sources[2], sources[2])
        event_topics = ("没有出现在摘要里的相关主题",)
        self.assertEqual(await self.runtime.recommendable_cards(cards, event_topics), ())
        matched = await self.runtime.recommendable_cards(cards, event_topics, required_card=exact)
        self.assertEqual(tuple(item.source_ref for item in matched), (sources[2],))
        self.assertEqual(await self.runtime.recommendable_cards(
            cards, event_topics, required_card=(sources[2], "different-event")), ())
        self.assertEqual(await self.runtime.recommendable_cards(
            cards, event_topics, required_card=exact, excluded_targets=(sources[2],)), ())
        store = TaskStore(Path(self.temp.name) / "recommendations.sqlite")
        token = store.claim_recommendation("first-recipient", sources[0])
        store.settle_recommendation("first-recipient", sources[0], token, submitted=True)
        unknown = store.claim_recommendation("first-recipient", sources[1])
        excluded = store.recommendation_exclusions("first-recipient")
        self.assertEqual(set(excluded), set(sources[:2]))
        remaining = await self.runtime.recommendable_cards(cards, topics, excluded_targets=excluded)
        self.assertEqual(tuple(item.source_ref for item in remaining), (sources[2],))
        other = await self.runtime.recommendable_cards(
            cards, topics, excluded_targets=store.recommendation_exclusions("other-recipient"),
        )
        self.assertEqual(tuple(item.source_ref for item in other), tuple(sources[:2]))

        store.settle_recommendation("first-recipient", sources[1], unknown, submitted=False)
        remaining = await self.runtime.recommendable_cards(
            cards, topics, excluded_targets=store.recommendation_exclusions("first-recipient"),
        )
        self.assertEqual(tuple(item.source_ref for item in remaining), tuple(sources[1:]))

    async def evidence(self, text):
        for _ in range(100):
            rows = await self.runtime.recall("query", (self.scope,))
            if any(row.text == text for row in rows):
                return rows
            await asyncio.sleep(.025)
        self.fail(f"Memory not published: {text}")

    def content_event(self, event, summary, origin="original", expires=None):
        url = "https://example.org/article"
        return SourceEvent(event, self.scope, summary, "principal", source_kind="content_read",
                           role="confirmed", source_ref=url, delivery_ref=origin,
                           authorization_ref="verified", card=ContentCard("Article", summary, url, expires))

    async def test_url_keyword_finds_card_when_summary_index_misses(self):
        from dataclasses import replace
        from unittest.mock import patch

        self.runtime.authorize_source = lambda ref, principal: ref == "verified"
        event = self.content_event("link-search", "介绍图书馆的活动")
        url = "https://www.bilibili.com/opus/1234567890123456789"
        await self.runtime.submit(replace(event, source_ref=url, card=replace(event.card, url=url)))
        await self.evidence("Article\n介绍图书馆的活动\n" + url)
        with patch.object(self.backend, "search_keywords", return_value=[]):
            for query in ("1234567890123456789", "1234567890123456"):
                hits = await self.runtime.recall(query, (self.scope,), require_keywords=True)
                self.assertEqual([h.source_ref for h in hits], [url])
            self.runtime.authorize_source = lambda *_: False
            self.assertFalse(await self.runtime.recall("1234567890123456", (self.scope,), require_keywords=True))

    async def test_private_card_replaces_only_matching_public_read_receipt(self):
        from dataclasses import replace

        self.runtime.authorize_source = lambda ref, principal: ref == "verified"
        origin = self.content_event("read-card", "松塔的介绍")
        url = origin.source_ref
        origin = replace(origin, card=replace(origin.card, excerpts=("松塔成熟时会张开鳞片。",)))
        await self.runtime.submit(origin)
        await self.evidence("Article\n松塔的介绍\n" + url)
        public = Scope("tenant", "bot", "public", "principal")
        await self.runtime.set_enabled(public, True)
        await self.runtime.set_grant(public, "principal", "principal", allowed=True, authorize=lambda *_: True)
        receipt = "已阅读公开网页：松塔 " + url
        for event, text, ref in (("receipt", receipt, url), ("comment", "松塔的公开评论", url),
                                 ("second", receipt + "2", url + "2")):
            self.assertEqual(await self.runtime.submit(SourceEvent(
                event, public, text, "principal", source_kind="public_activity", source_ref=ref,
                role="confirmed", authorization_ref="verified")), "accepted")
        for _ in range(100):
            if len(await self.runtime.recall("松塔", (public,), require_keywords=True)) == 3:
                break
            await asyncio.sleep(.02)
        self.assertEqual(len(self.backend.points), 4)
        params = dict(principal="principal", purpose="private_chat")
        hits = await self.runtime.recall("松塔", (self.scope,), require_keywords=True, **params)
        self.assertEqual([hit.event_id for hit in hits], ["read-card", "comment", "second"])
        self.assertTrue(await self.runtime.evidence_active(hits))
        for _, point in self.backend.points.values():
            point["score_details"] = {"semantic_score": .85}
        hits = await self.runtime.recall("刚刚看的内容具体说了什么？", (self.scope,), automatic=True, **params)
        self.assertEqual([hit.event_id for hit in hits], ["read-card", "comment", "second"])
        self.assertIn("摘录：松塔成熟时会张开鳞片。", hits[0].text)
        self.assertLessEqual(sum(len(hit.text.encode()) for hit in hits), self.runtime.token_budget)
        card = next(point for _, point in self.backend.points.values() if point.get("metadata", {}).get("card_id"))
        card["score_details"]["semantic_score"] = .1
        fallback = await self.runtime.recall("松塔", (self.scope,), automatic=True, **params)
        self.assertEqual(fallback[0].event_id, "receipt")
        self.runtime.allow_cards = False
        fallback = await self.runtime.recall("松塔", (self.scope,), require_keywords=True, **params)
        self.assertEqual(fallback[0].event_id, "receipt")

    async def test_private_feedback_uses_card_source_without_changing_card_anchor(self):
        self.runtime.authorize_source = lambda ref, principal: ref == "verified" and principal == "principal"
        origin = self.content_event("read", "已读正文")
        await self.runtime.submit(origin)
        existing, = await self.evidence("Article\n已读正文\nhttps://example.org/article")
        feedback = SourceEvent("review", self.scope, "这篇的案例很清楚", "principal", source_kind="content_feedback",
                               role="confirmed", source_ref=origin.source_ref, authorization_ref="verified")
        with patch.object(self.backend, "add", wraps=self.backend.add) as write:
            self.assertEqual(await self.runtime.submit(feedback), "accepted")
            combined = await self.evidence(feedback.text)
        self.assertFalse(write.call_args.kwargs["infer"])
        new = next(hit for hit in combined if hit.source_kind == "content_feedback")
        card = next(hit for hit in combined if hit.card_id)
        self.assertIsNone(new.card_id)
        self.assertEqual(new.source_ref, card.source_ref)
        self.assertEqual((card.card_id, card.card_version), (existing.card_id, existing.card_version))
        await self.runtime.erase(self.scope, event_id=feedback.event_id)
        refreshed, = await self.evidence("Article\n已读正文\nhttps://example.org/article")
        self.assertEqual((refreshed.card_id, refreshed.card_version), (card.card_id, card.card_version))
        self.assertTrue(await self.runtime.evidence_active((refreshed,)))
        self.assertFalse(await self.runtime.evidence_active((new,)))

    async def test_card_waits_for_index_and_retracts_with_source(self):
        self.runtime.authorize_source = lambda ref, principal: True
        self.assertEqual(await self.runtime.submit(self.content_event("read", "slow")), "accepted")
        self.assertTrue(await asyncio.to_thread(self.backend.extracting.wait, 2))
        self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])
        self.backend.resume.set()
        hits = await self.evidence("Article\nslow\nhttps://example.org/article")
        self.assertEqual(hits[0].card_version, 1)
        await self.runtime.erase(self.scope, event_id="original")
        self.assertFalse(await self.runtime.evidence_active(hits))
        self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])
        self.assertEqual(await self.runtime.submit(self.content_event("retry", "slow")), "denied")

    async def test_card_retries_partial_write_and_expires_before_send(self):
        self.runtime.authorize_source = lambda ref, principal: True
        event = self.content_event("read", "partial", expires="2099-01-01")
        self.assertEqual(await self.runtime.submit(event), "accepted")
        hits = await self.evidence("Article\npartial\nhttps://example.org/article")
        self.assertTrue(self.backend.failed_once)
        with patch.object(self.runtime, "_unexpired", return_value=False):
            self.assertFalse(await self.runtime.evidence_active(hits))
            self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])

    async def test_card_update_invalidates_old_evidence(self):
        self.runtime.authorize_source = lambda ref, principal: True
        await self.runtime.submit(self.content_event("read", "first"))
        first = await self.evidence("Article\nfirst\nhttps://example.org/article")
        await self.runtime.submit(self.content_event("reread", "second", origin="next"))
        self.assertFalse(await self.runtime.evidence_active(first))
        second = await self.evidence("Article\nsecond\nhttps://example.org/article")
        self.assertEqual(second[0].card_id, first[0].card_id)
        self.assertEqual(second[0].card_version, 2)

    async def test_repair_missing_card_point(self):
        self.runtime.authorize_source = lambda ref, principal: True
        await self.runtime.submit(self.content_event("original-read", "first"))
        first = await self.evidence("Article\nfirst\nhttps://example.org/article")
        self.backend.delete(first[0].memory_id, self.scope.namespace)
        self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])
        self.assertTrue(self.runtime.request_card_repair(self.scope, first[0].card_id))
        repaired = await self.evidence("Article\nfirst\nhttps://example.org/article")
        self.assertEqual(repaired[0].card_id, first[0].card_id)

    async def test_card_intent_requires_link_and_excludes_search(self):
        from unittest.mock import AsyncMock
        from fat_fish.integrations.web_search import verified_link_read

        url = "https://example.org/article"
        with patch("fat_fish.commands.contextual_intent.classify_scoped_intent",
                   AsyncMock(side_effect=["read", "read", "other", None])) as model:
            self.assertFalse(await verified_link_read(None, "origin", url))
            self.assertFalse(await verified_link_read(None, "origin", "请读 " + url + " " + url))
            model.assert_not_called()
            self.assertTrue(await verified_link_read(None, "origin", "Please read " + url))
            self.assertTrue(await verified_link_read(None, "origin", "请阅读 " + url))
            self.assertFalse(await verified_link_read(None, "origin", "Search for pages related to " + url))
            self.assertFalse(await verified_link_read(None, "origin", "Search for more and read " + url))

    async def test_recall_uses_persisted_platform_and_leaves_legacy_origin_unknown(self):
        from fat_fish.communication.model import key

        source = key(key("bilibili", "fixture", "bot", "private", "peer", "dm"), "peer")
        self.runtime.authorize_source = lambda ref, principal: ref == source and principal == "principal"
        await self.runtime.submit(SourceEvent("from-bili", self.scope, "recorded message", "principal",
                                              authorization_ref=source))
        recorded, = await self.evidence("recorded message")
        self.assertEqual(recorded.recorded_platform, "bilibili")
        with self.runtime._db(True) as db:
            db.execute("UPDATE publication SET direct=0 WHERE memory=?", (recorded.memory_id,))
        inferred, = await self.evidence("recorded message")
        self.assertIsNone(recorded.extraction_platform)
        self.assertIsNone(inferred.recorded_platform)
        self.assertEqual(inferred.extraction_platform, "bilibili")
        self.runtime.authorize_source = lambda *_: True
        group_source = key(key("qq", "fixture", "bot", "group", "peer", ""), "peer")
        with self.runtime._db(True) as db:
            db.execute("UPDATE job SET authorization_ref=? WHERE event=?", (group_source, "from-bili"))
        group_inferred, = await self.evidence("recorded message")
        self.assertIsNone(group_inferred.extraction_platform)
        await self.runtime.submit(SourceEvent("legacy", self.scope, "legacy message", "principal"))
        hits = await self.evidence("legacy message")
        self.assertIsNone(next(hit for hit in hits if hit.text == "legacy message").recorded_platform)

    async def test_owner_bili_card_records_bili_even_when_exploration_started_in_qq(self):
        from dataclasses import replace
        from fat_fish.communication.model import key

        summary = "private Bilibili reading"
        url = "https://www.bilibili.com/video/BV1v9sj6qE5x"
        event = self.content_event("bili-exploration", summary)
        room = key("qq", "fixture", "bot", "private", "peer", "thread")
        source = key("owner-bili-evidence", "42", "principal", room, "peer")
        self.runtime.authorize_source = lambda ref, principal: ref == source and principal == "principal"
        await self.runtime.submit(replace(event, source_ref=url, authorization_ref=source,
                                          card=ContentCard("Video", summary, url)))
        recalled, = await self.evidence(f"Video\n{summary}\n{url}")
        self.assertEqual(recalled.recorded_platform, "bilibili")

    async def test_automatic_recall_rejects_low_and_missing_cosine(self):
        await self.runtime.submit(SourceEvent("one", self.scope, "unrelated", "principal"))
        await self.runtime.submit(SourceEvent("two", self.scope, "related", "principal"))
        await self.evidence("related")
        points = self.backend.scan(self.scope.namespace)
        points[0].update(score=.99, score_details={"semantic_score": .36})
        points[1].update(score=.24, score_details={"semantic_score": .55})
        hit, = await self.runtime.recall("query", (self.scope,), automatic=True)
        self.assertEqual((hit.text, hit.score, hit.semantic_score), ("related", .24, .55))
        del points[1]["score_details"]
        self.assertEqual(await self.runtime.recall("query", (self.scope,), automatic=True), [])
        self.assertEqual(len(await self.runtime.recall("query", (self.scope,))), 2)

    async def test_keyword_search_excludes_irrelevant_vector_hits(self):
        text = "已阅读公开网页：IANA 保留域名"
        self.assertEqual(await self.runtime.submit(
            SourceEvent("keyword", self.scope, text, "principal")), "accepted")
        await self.runtime.submit(SourceEvent("partially-matched", self.scope, "IANA 坐标", "principal"))
        await self.evidence("IANA 坐标")
        await self.evidence(text)
        matches = await self.runtime.recall("iana 域名", (self.scope,), require_keywords=True)
        self.assertEqual([item.text for item in matches], [text])
        self.assertEqual(await self.runtime.recall("聪明", (self.scope,), require_keywords=True), [])

    def test_extraction_context_contains_only_authorized_same_speaker_and_scope(self):
        scope = Scope("tenant", "bot", "group", "original-room")
        elsewhere = Scope("tenant", "bot", "group", "other-room")
        revoked = set()
        backend = FaultBackend()
        runtime = MemoryRuntime(Path(self.temp.name) / "context.sqlite", lambda: backend,
                                authorize_source=lambda source, principal: source not in revoked)
        runtime._init()
        runtime.backend = backend
        with runtime._db(True) as db:
            db.executemany("INSERT INTO policy(scope,enabled) VALUES (?,1)", [(scope.namespace,), (elsewhere.namespace,)])

        def publish(event):
            self.assertEqual(runtime._submit(event), "accepted")
            action, row = runtime._next()
            self.assertEqual(action, "write")
            runtime._write(row)

        publish(SourceEvent("known", scope, "same speaker fact", "principal", authorization_ref="known"))
        publish(SourceEvent("speaker", scope, "other speaker fact", "other", authorization_ref="speaker"))
        publish(SourceEvent("crossed", elsewhere, "other room fact", "principal", authorization_ref="crossed"))
        publish(SourceEvent("revoked", scope, "revoked fact", "principal", authorization_ref="revoked"))
        revoked.add("revoked")
        self.assertEqual(runtime._submit(SourceEvent("next", scope, "a new fact", "principal", authorization_ref="next")),
                         "accepted")
        action, row = runtime._next()
        self.assertEqual(action, "write")
        self.assertEqual(runtime._known_facts(row), ["same speaker fact"])

    async def test_partial_recovery_and_event_idempotency(self):
        event = SourceEvent("event", self.scope, "partial", "principal")
        self.assertEqual(await self.runtime.submit(event), "accepted")
        self.assertEqual(await self.runtime.submit(event), "duplicate")
        await self.evidence("partial")
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual(len(set(self.backend.calls)), 1)
        self.assertEqual([point["memory"] for point in self.backend.scan(self.scope.namespace)], ["partial"])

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
        # Wait for the worker's visibility fence to clear after compensation.
        restored = await self.evidence("normal")
        self.assertEqual([item.text for item in restored], ["normal"])
        self.assertEqual(await self.runtime.submit(SourceEvent("second", self.scope, "slow", "principal")), "denied")

    async def test_restart_republishes_durable_receipt_without_reextracting(self):
        await self.runtime.close()
        event = SourceEvent("receipted", self.scope, "durable", "principal")
        self.assertEqual(self.runtime._submit(event), "accepted")
        _, row = self.runtime._next()
        self.runtime._persist(row)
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

    async def test_explicit_search_waits_for_scoped_keyword_results(self):
        import time

        text = "project violet"
        await self.runtime.submit(SourceEvent("entry", self.scope, text, "principal"))
        await self.evidence(text)
        shared = Scope("tenant", "bot", "public", "channel")
        await self.runtime.set_enabled(shared, True)
        await self.runtime.set_grant(shared, "owner", "principal", allowed=True, authorize=lambda *_: True)
        calls = []

        def slow_search(query, scope, limit):
            calls.append(scope)
            time.sleep(.15)
            return self.backend.search(query, scope, limit)

        options = dict(principal="principal", purpose="private_chat", require_keywords=True)
        with patch.object(self.backend, "search_keywords", slow_search):
            rows = await self.runtime.recall("violet", (self.scope,), **options)
            self.assertEqual(calls, [self.scope.namespace, shared.namespace])
            self.assertEqual([row.text for row in rows], [text])
        with patch.object(self.backend, "search_keywords", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                await self.runtime.recall("violet", (self.scope,), **options)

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

    async def test_whitelisted_group_defaults_on_and_respects_explicit_off(self):
        room = Scope("local", "ffa", "group", "room")
        other = Scope("local", "ffa", "group", "other")
        allowed = set()
        self.runtime.group_default = lambda scope: scope.owner in allowed
        self.assertFalse(await self.runtime.enabled(room))
        allowed.add("room")
        self.assertTrue(await self.runtime.enabled(room))
        self.assertFalse(await self.runtime.enabled(other))
        await self.runtime.set_enabled(room, False)
        allowed.clear()
        self.assertFalse(await self.runtime.enabled(room))
        allowed.add("room")
        self.assertFalse(await self.runtime.enabled(room))
        await self.runtime.set_enabled(room, True)
        self.assertTrue(await self.runtime.enabled(room))
        allowed.clear()
        self.assertFalse(await self.runtime.enabled(room))

    async def test_groups_opt_in_and_untrusted_roles_are_rejected(self):
        group = Scope("tenant", "bot", "group", "group")
        event = SourceEvent("group-event", group, "same words", "principal")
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
            self.assertEqual(row.text, "same words")
        points = self.backend.scan(group.namespace)
        self.assertEqual({point["metadata"]["ffa_speaker"] for point in points}, {row.speaker for row in rows})
        self.assertEqual(await self.runtime.recall("query", (self.scope,)), [])


if __name__ == "__main__":
    unittest.main()
