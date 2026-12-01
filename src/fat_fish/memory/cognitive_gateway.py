"""Admission and native receipt mapping for the replacement memory path."""

import asyncio
import json
from hashlib import sha256
import sqlite3
from time import time

from fat_fish.communication.model import ChatKind, MessageEvent, MessageRetraction, key
from fat_fish.memory.capture import CaptureQueue, ExtractionWorker
from fat_fish.memory.erasure import LedgerError
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.policy import Audience, ScopeKind, ScopeRef
from fat_fish.memory.records import EventRecord, SourceRecord
from fat_fish.memory.reply_guard import (
    Dependency, PropertyDependency, ProtectedReply, RelationDependency, RelationPath, ReplyStamp,
)
from fat_fish.memory.retrieval import CognitiveRetrieval
from fat_fish.memory.semantic_query import RecallDecision, select, understand
from fat_fish.memory.source_ingress import SourceIngress
from fat_fish.memory.structured_memory import extract, refine_memory


PLAN_TIMEOUT = 2.75
SELECTION_TIMEOUT = 6.0
SEMANTIC_TIMEOUT = 8.5


class CognitiveMemoryGateway:
    def __init__(self, agent: str, queue: CaptureQueue):
        self.agent = agent
        self.queue = queue
        self.sources = SourceIngress(queue.repository, agent)
        self._worker = None

    def start_extraction_worker(self, provider_for, authorize):
        if self._worker is not None:
            raise RuntimeError("This memory runtime already owns an extraction worker")
        self._worker = ExtractionWorker(self, provider_for, authorize)
        self._worker.start()
        return self._worker.ready

    async def stop_extraction_worker(self):
        if self._worker is not None:
            await self._worker.stop()
            self._worker = None

    def _scope(self, conversation, principal: str) -> ScopeRef:
        if not principal:
            raise PermissionError("A memory turn requires an admitted principal")
        if conversation.kind == ChatKind.PRIVATE:
            return ScopeRef(self.agent, ScopeKind.PRIVATE, principal)
        if conversation.kind == ChatKind.GROUP:
            return ScopeRef(self.agent, ScopeKind.GROUP, conversation.storage_key)
        raise PermissionError("Unsupported memory conversation")

    def audience(self, event: MessageEvent, principal: str, authorization_revision: int) -> Audience:
        return Audience(self.agent, principal, self._scope(event.conversation, principal),
                        authorization_revision)

    def _incoming(self, event, principal):
        scope = self._scope(event.conversation, principal)
        occurred = int(event.timestamp * 1000)
        provider = event.conversation.provider
        source = SourceRecord(scope, event.event_id, "platform_message",
                              key(provider.platform, provider.instance), "direct_self",
                              event.event_id, occurred, author=principal)
        snippet = event.text[:1500] if event.text and not sensitive_information(event.text) else None
        return EventRecord(source, event.event_id, "inbound", "observed", "user",
                           occurred, snippet, actor_ref=principal,
                           payload={"conversation": event.conversation.storage_key,
                                    "sender": event.sender.storage_key})

    def on_inbound(self, event: MessageEvent, principal: str, verify) -> bool:
        return self.queue.offer(self._incoming(event, principal), verify)

    async def capture_inbound(self, event: MessageEvent, principal: str, verify) -> int:
        return (await self.capture_completed_turn((event,), principal, verify))[0]

    async def capture_completed_turn(self, events, principal: str, verify, *, deliveries=(), scope_generation=None):
        """The caller provides admitted messages only after successful delivery."""
        committed = await asyncio.to_thread(self.commit_completed_turn, events, principal, verify,
                                            deliveries=deliveries, scope_generation=scope_generation)
        self.notify_committed_turn()
        return committed

    def commit_completed_turn(self, events, principal, verify, *, deliveries, scope_generation, blocking=True):
        events = tuple(events)
        if not events or any(event.conversation != events[0].conversation or event.sender != events[0].sender
                             for event in events):
            raise ValueError("Capture inputs must belong to one admitted turn")
        records = tuple(self._incoming(event, principal) for event in events)
        sent, utterances = [], {}
        for delivery in deliveries:
            receipt, timestamp = delivery[:2]
            text = delivery[2] if len(delivery) == 3 else None
            record = self._delivery(events[-1], principal, receipt, "submitted", timestamp)
            sent.append(record)
            if isinstance(text, str) and text.strip() and not sensitive_information(text):
                utterances[record.source.key] = text[:1000]
        return self.queue.repository.record_completed_turn(records, self.queue.clock(), authorize=verify,
                                                          deliveries=sent, utterances=utterances,
                                                          scope_generation=scope_generation, blocking=blocking)

    def notify_committed_turn(self):
        if self._worker is not None:
            self._worker.notify()

    async def extract_next(self, provider_for, authorize):
        """Process one lease. Provider choice and current admission remain caller-owned."""
        repository = self.queue.repository
        job = await asyncio.to_thread(repository.claim_extraction, self.queue.clock())
        if job is None:
            return False
        stage = "authorization"
        reason = "AuthorizationChanged"
        try:
            if await asyncio.to_thread(authorize, job):
                # Provider selection is followed by two independently bounded
                # model calls. Leave enough lease time for both and publishing.
                async with asyncio.timeout(46):
                    stage = "extraction"
                    provider = await provider_for(job)
                    async def read_current():
                        snapshot = repository.provider_snapshot()
                        if not await asyncio.to_thread(authorize, job):
                            raise PermissionError("Extraction source is no longer authorized")
                        now = self.queue.clock()
                        candidates = await asyncio.to_thread(repository.extraction_candidates, job, now)
                        live = await asyncio.to_thread(repository.current_extraction, job, self.queue.clock())
                        if live is None or live["snippet"] != job["snippet"]:
                            raise PermissionError("Extraction source changed")
                        return candidates, snapshot

                    def verify_dispatch():
                        if not authorize(job):
                            raise PermissionError("Extraction identity changed before dispatch")
                        repository.require_provider_snapshot(snapshot)

                    candidates, snapshot = await read_current()
                    claims = await extract(provider, job["snippet"], job["occurred_at"], candidates=candidates,
                                           before_dispatch=verify_dispatch)
                    observations, conjunctions = (), ()
                    if claims and candidates:
                        stage = "observation"
                        refreshed, snapshot = await read_current()
                        expected = {(row["id"], row["rev"], row["content_hash"]) for row in candidates}
                        observation_rows = tuple(row for row in refreshed
                            if (row["id"], row["rev"], row["content_hash"]) in expected)
                        if observation_rows:
                            try:
                                observations, conjunctions = await refine_memory(
                                    provider, job["snippet"], observation_rows, claims,
                                    before_dispatch=verify_dispatch)
                            except ValueError:
                                # A malformed optional inference cannot suppress
                                # the independently validated direct evidence.
                                observations, conjunctions = (), ()
                stage = "publication"
                if await asyncio.to_thread(repository.apply_extraction, job, claims, self.queue.clock(),
                                           authorize=lambda: authorize(job), candidates=candidates,
                                           observations=observations, conjunctions=conjunctions):
                    return True
        except (TimeoutError, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            reason = f"{stage}:{type(exc).__name__}"
        await asyncio.to_thread(repository.retry_extraction, job, self.queue.clock(), reason=reason)
        return True

    async def semantic_snapshot(self, event, principal, authorization_revision, history_revision,
                                provider, *, dialogue=(), embedding=None, space=None, verify=lambda: True,
                                draft_answer=False, plan_timeout=PLAN_TIMEOUT, plan=None, on_plan=None,
                                explicit=False):
        """Build a bounded, revision-stamped snapshot for an explicit lookback."""
        message = event.text
        empty_stamp = _reply_stamp(event, authorization_revision, history_revision, ())
        if not message or sensitive_information(message):
            return RecallDecision("abstain", (), ()), empty_stamp
        audience = self.audience(event, principal, authorization_revision)
        repository = self.queue.repository
        retrieval = CognitiveRetrieval(repository, embedding, space=space)

        def authorize_dispatch():
            if not verify():
                raise PermissionError("Memory query authorization changed")

        try:
            async with asyncio.timeout(SEMANTIC_TIMEOUT):
                if plan is None:
                    try:
                        async with asyncio.timeout(plan_timeout):
                            plan = await understand(provider, message, dialogue, now=self.queue.clock(),
                                                    before_dispatch=authorize_dispatch, explicit=explicit)
                    except (TimeoutError, ValueError, RuntimeError) as exc:
                        return RecallDecision("planning_unavailable", (), (), failure=type(exc).__name__), empty_stamp
                    if on_plan is not None:
                        on_plan(plan)
                if plan.route != "deep":
                    return RecallDecision(plan.route, (), ()), empty_stamp
                candidates = {}
                for ordinal, target in enumerate(plan.targets, 1):
                    now = self.queue.clock()
                    temporal = {"valid_at": target.valid_at, "known_at": target.known_at,
                                "valid_window": target.valid_window}
                    if target.node_kind is not None:
                        ordered = await asyncio.to_thread(_property_documents, repository, audience, now, target)
                        label = json.dumps({"target": target.text, "anchor": target.anchor,
                                            "kind": target.node_kind, "attribute": target.attribute,
                                            "valid_at_ms": target.valid_at, "known_at_ms": target.known_at},
                                           ensure_ascii=False)
                        candidates[f"{ordinal}. {label}"] = ordered
                        continue
                    result = await retrieval.recall(audience, target.text, now, deep=True,
                                                    assistant_quotes=target.assistant_quotes, **temporal)
                    expected = {(hit.item_id, hit.revision): hit.digest for hit in result.hits}
                    documents = await asyncio.to_thread(repository.authorized_documents, audience,
                                                        self.queue.clock(), item_refs=tuple(expected),
                                                        limit=max(12, len(expected)),
                                                        assistant_quotes=target.assistant_quotes, **temporal)
                    by_ref = {(row["id"], row["rev"]): row for row in documents
                              if expected[(row["id"], row["rev"])] == row["content_hash"]}
                    ordered = tuple(by_ref[item] for item in expected if item in by_ref)
                    if target.assistant_quotes:
                        ordered = tuple({**row, "query_assistant_quotes": True} for row in ordered)
                        label = json.dumps({"target": target.text, "speaker": "assistant"}, ensure_ascii=False)
                    elif target.path:
                        seeds = tuple(row["id"] for row in ordered[:6])
                        paths = await asyncio.to_thread(repository.directed_paths, audience, now, seeds,
                                                        anchor=target.anchor, steps=target.path,
                                                        valid_at=target.valid_at, known_at=target.known_at)
                        refs = tuple({(edge["id"], edge["rev"]) for path in paths for edge in path})
                        relation_rows = await asyncio.to_thread(repository.authorized_documents, audience,
                                                               self.queue.clock(), item_refs=refs,
                                                               limit=max(12, len(refs)), **temporal)
                        by_ref = {(row["id"], row["rev"]): row for row in relation_rows}
                        rows = []
                        for path in paths:
                            keys = tuple((edge["id"], edge["rev"]) for edge in path)
                            if any(ref not in by_ref or by_ref[ref]["content_hash"] != edge["content_hash"]
                                   for ref, edge in zip(keys, path)):
                                continue
                            dependency = RelationPath(seeds, target.anchor, target.path,
                                                      tuple(_edge_identity(edge) for edge in path),
                                                      target.valid_at, target.known_at)
                            rows.extend({**by_ref[ref], "query_relation": dependency, "path_ordinal": index,
                                         "query_valid_at": target.valid_at, "query_known_at": target.known_at}
                                        for index, ref in enumerate(keys))
                        ordered = tuple(rows)
                        label = json.dumps({"target": target.text, "anchor": target.anchor,
                                            "path": target.path, "valid_at_ms": target.valid_at,
                                            "known_at_ms": target.known_at}, ensure_ascii=False)
                    elif target.predicate is not None:
                        seeds = tuple(row["id"] for row in ordered[:6])
                        edges = await asyncio.to_thread(repository.directed_relations, audience, now, seeds,
                                                        predicate=target.predicate, inbound=target.incoming,
                                                        anchor_label=target.anchor)
                        by_claim = {edge["id"]: edge for edge in edges}
                        relation_rows = await asyncio.to_thread(repository.authorized_documents, audience,
                                                               self.queue.clock(), item_ids=tuple(by_claim))
                        ordered = []
                        for row in relation_rows:
                            edge = by_claim[row["id"]]
                            if (row["rev"], row["content_hash"]) != (edge["rev"], edge["content_hash"]):
                                continue
                            dependency = RelationDependency(seeds, target.predicate, target.incoming,
                                                            edge["origin_node"], edge["destination_node"],
                                                            edge["source_key"], target.anchor)
                            ordered.append({**row, "query_relation": dependency})
                        ordered = tuple(ordered)
                        label = json.dumps({"target": target.text, "predicate": target.predicate,
                                            "direction": "incoming" if target.incoming else "outgoing"},
                                           ensure_ascii=False)
                    elif any(value is not None for value in temporal.values()):
                        ordered = tuple({**row, **{f"query_{name}": value for name, value in temporal.items()}}
                                        for row in ordered)
                        label = json.dumps({"target": target.text, "valid_at_ms": target.valid_at,
                                            "known_at_ms": target.known_at, "valid_window_ms": target.valid_window},
                                           ensure_ascii=False)
                    else:
                        label = target.text
                        try:
                            related = await asyncio.to_thread(repository.graph_candidates, audience,
                                self.queue.clock(), tuple(row["id"] for row in ordered[:4]), limit=4, hops=2)
                        except (sqlite3.Error, LedgerError):
                            related = ()
                        ordered += tuple(row for row in related if (row["id"], row["rev"]) not in by_ref)
                    candidates[f"{ordinal}. {label}"] = ordered
                if not all(candidates.values()):
                    available = tuple(row for rows in candidates.values() for row in rows)
                    return RecallDecision("abstain", available, ()), empty_stamp
                # All targets may await separate retrieval work. Re-load their exact
                # revisions under current access before transmitting any evidence.
                snapshot = repository.provider_snapshot()
                def current_candidates():
                    check_time = self.queue.clock()
                    return all(current_target(documents, check_time) for documents in candidates.values())

                def current_target(documents, check_time):
                    temporal = {name: documents[0].get(f"query_{name}")
                                for name in ("valid_at", "known_at", "valid_window")}
                    temporal["assistant_quotes"] = bool(documents[0].get("query_assistant_quotes"))
                    expected = {_evidence_revision(row) for row in documents}
                    refs = tuple({(row["id"], row["rev"]) for row in documents})
                    live = repository.authorized_documents(audience, check_time, limit=max(12, len(refs)),
                                                           item_refs=refs, **temporal)
                    if expected != {_evidence_revision(row) for row in live}:
                        return False
                    checked_paths = set()
                    property_cache = {}
                    for row in documents:
                        relation = row.get("query_relation")
                        if isinstance(relation, RelationPath):
                            if relation in checked_paths:
                                continue
                            checked_paths.add(relation)
                        if relation and not _relation_still_current(
                            repository, audience, check_time, relation, row["id"], row["rev"],
                            property_cache=property_cache,
                        ):
                            return False
                    return True

                if not await asyncio.to_thread(current_candidates):
                    return RecallDecision("abstain", (), ()), empty_stamp

                def dispatch_selection():
                    authorize_dispatch()
                    repository.require_provider_snapshot(snapshot)
                    if not current_candidates():
                        raise PermissionError("Memory evidence changed before model dispatch")
                    repository.require_provider_snapshot(snapshot)

                try:
                    async with asyncio.timeout(SELECTION_TIMEOUT):
                        decision = await select(provider, message, candidates, before_dispatch=dispatch_selection,
                                                draft_answer=draft_answer)
                except (TimeoutError, ValueError) as exc:
                    available = tuple(row for documents in candidates.values() for row in documents)
                    route = "unavailable" if isinstance(exc, TimeoutError) else "abstain"
                    return RecallDecision(route, available, (), failure=type(exc).__name__), empty_stamp
                if repository.provider_snapshot()[0] != snapshot[0]:
                    return RecallDecision("abstain", (), ()), empty_stamp
                # A combined draft was generated with every candidate in view.
                # Its declared support does not constrain what the model read.
                rows = decision.candidates if draft_answer and decision.draft else decision.support
                stamp = _reply_stamp(event, authorization_revision, history_revision, rows)
                return decision, stamp
        except TimeoutError:
            return RecallDecision("unavailable", (), (), failure="TimeoutError"), empty_stamp
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            return RecallDecision("abstain", (), (), failure=type(exc).__name__), empty_stamp

    def _delivery(self, event, principal, receipt, state, occurred):
        if state not in {"submitted", "failed", "unknown"} or not receipt:
            raise ValueError("A delivery transition requires a native result")
        scope = self._scope(event.conversation, principal)
        provider = event.conversation.provider
        digest = sha256(key(event.event_id, receipt, state).encode()).hexdigest()
        source = SourceRecord(scope, digest, "platform_delivery",
                              key(provider.platform, provider.instance), "verified_connector",
                              digest, occurred)
        return EventRecord(source, event.event_id, "delivery", state, "bot", occurred)

    async def on_receipt(self, event: MessageEvent, principal: str, receipt: str, state: str,
                         occurred: int, verify) -> int:
        return await self.queue.persist(self._delivery(event, principal, receipt, state, occurred), verify)

    def on_retraction(self, notice: MessageRetraction, principal: str, generation: int):
        scope = self._scope(notice.conversation, principal)
        return self.queue.repository.erase("source", scope, notice.event_id, generation, int(time() * 1000))


    def protected_reply(self, event: MessageEvent, principal: str, admission, history_revision,
                        *, clock=None):
        """Construct a per-turn guard before handing context to the model provider."""
        repository = self.queue.repository
        now = clock or (lambda: int(time() * 1000))
        address = event.conversation.storage_key

        def active():
            identity = admission()
            return identity is not None and identity[0] == principal

        def current_dependencies(stamp):
            identity = admission()
            if (identity is None or identity[0] != principal or identity[1] != stamp.authorization_revision
                    or stamp.destination != address
                    or stamp.turn_id != event.event_id or stamp.history_revision != history_revision()):
                return False
            audience = self.audience(event, principal, identity[1])
            groups = {}
            for dep in stamp.dependencies:
                groups.setdefault((dep.valid_at, dep.known_at, dep.valid_window, dep.assistant_quotes), []).append(dep)
            generations = set()
            check_time = now()
            try:
                checked_paths = set()
                property_cache = {}
                for (valid_at, known_at, valid_window, assistant_quotes), deps in groups.items():
                    refs = tuple({(dep.item_id, dep.revision) for dep in deps})
                    rows = repository.authorized_documents(audience, check_time, limit=max(12, len(refs)),
                        item_refs=refs, valid_at=valid_at,
                        known_at=known_at, valid_window=valid_window, assistant_quotes=assistant_quotes)
                    found = {(row["id"], row["rev"]): (row["content_hash"], row.get("effective_spans", ()))
                             for row in rows}
                    if (any(found.get((dep.item_id, dep.revision)) != (dep.evidence_digest, dep.effective_spans)
                            for dep in deps)
                            or any(row["ledger_seq"] != stamp.ledger_seq for row in rows)):
                        return False
                    generations.update((row["scope_id"], row["generation"]) for row in rows)
                    for dep in deps:
                        relation = dep.relation
                        if relation is None:
                            continue
                        if isinstance(relation, RelationPath):
                            if relation in checked_paths:
                                continue
                            checked_paths.add(relation)
                        if not _relation_still_current(repository, audience, check_time,
                                                       relation, dep.item_id, dep.revision,
                                                       property_cache=property_cache):
                            return False
            except (PermissionError, LedgerError, sqlite3.Error, ValueError):
                return False
            return tuple(sorted(generations)) == stamp.scope_generations

        return ProtectedReply(repository.fence, active, current_dependencies)


    def prompt_snapshot(self, event: MessageEvent, principal: str, authorization_revision: int,
                        history_revision: int, now: int):
        """Return current snippets with the exact revisions to recheck on handoff."""
        audience = self.audience(event, principal, authorization_revision)
        rows = self.queue.repository.authorized_documents(audience, now)
        return tuple(row["body"] for row in rows), _reply_stamp(
            event, authorization_revision, history_revision, rows)


def _evidence_revision(row):
    return row["id"], row["rev"], row["content_hash"], row["ledger_seq"], row.get("effective_spans", ())


def _edge_identity(edge):
    return edge["id"], edge["rev"], edge["origin_node"], edge["destination_node"], edge["source_key"]


def _property_documents(repository, audience, now, target):
    properties = repository.node_properties(audience, now, target.node_kind, target.anchor,
                                            attribute=target.attribute, valid_at=target.valid_at,
                                            known_at=target.known_at)
    refs = tuple(dict.fromkeys((row["item_id"], row["rev"]) for row in properties))
    rows = repository.authorized_documents(audience, now, item_refs=refs, limit=max(12, len(refs)),
                                           valid_at=target.valid_at, known_at=target.known_at)
    by_ref = {(row["id"], row["rev"]): row for row in rows}
    return tuple({
        **by_ref[(prop["item_id"], prop["rev"])], "query_valid_at": target.valid_at,
        "query_known_at": target.known_at, "node_property": {"attribute": prop["attribute"], "value": prop["value"]},
        "query_relation": PropertyDependency(target.node_kind, target.anchor, prop["attribute"],
                                             prop["node_id"], prop["source_key"], prop["value"],
                                             target.valid_at, target.known_at),
    } for prop in properties if (prop["item_id"], prop["rev"]) in by_ref)


def _relation_still_current(repository, audience, now, relation, item_id, revision, *, property_cache):
    if isinstance(relation, PropertyDependency):
        key = relation.kind, relation.label, relation.attribute, relation.valid_at, relation.known_at
        if key not in property_cache:
            properties = repository.node_properties(audience, now, relation.kind, relation.label,
                                                    attribute=relation.attribute, valid_at=relation.valid_at,
                                                    known_at=relation.known_at)
            property_cache[key] = {(prop["item_id"], prop["rev"], prop["node_id"], prop["source_key"], prop["value"])
                                   for prop in properties}
        return (item_id, revision, relation.node_id, relation.source_key, relation.value) in property_cache[key]
    if isinstance(relation, RelationPath):
        paths = repository.directed_paths(audience, now, relation.seeds,
                                          anchor=relation.anchor, steps=relation.steps,
                                          valid_at=relation.valid_at, known_at=relation.known_at)
        return any(tuple(map(_edge_identity, path)) == relation.edges for path in paths)
    edges = repository.directed_relations(audience, now, relation.seeds,
                                          predicate=relation.predicate, inbound=relation.inbound,
                                          anchor_label=relation.anchor)
    expected = item_id, revision, relation.origin_node, relation.destination_node, relation.source_key
    return any(_edge_identity(edge) == expected for edge in edges)


def _reply_stamp(event, authorization_revision, history_revision, rows):
    return ReplyStamp(event.event_id, event.conversation.storage_key, authorization_revision,
                      tuple(sorted({(row["scope_id"], row["generation"]) for row in rows})),
                      rows[0]["ledger_seq"] if rows else 0, history_revision,
                      tuple(Dependency(row["id"], row["rev"], row["content_hash"],
                                       row.get("query_valid_at"), row.get("query_known_at"),
                                       row.get("query_valid_window"), row.get("query_relation"),
                                       row.get("effective_spans", ()), bool(row.get("query_assistant_quotes")))
                            for row in rows))
