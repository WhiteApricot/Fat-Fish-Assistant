"""Read and repair published content cards within the memory governance boundary."""

import asyncio
import json

from fat_fish.memory.evidence import Evidence
from fat_fish.memory.snapshots import read_snapshot


class ContentCards:
    def __init__(self, *, connect, load_card, is_unexpired, source_authorized, scan,
                 available, evidence_active, limit):
        self._connect = connect
        self._load_card = load_card
        self._is_unexpired = is_unexpired
        self._source_authorized = source_authorized
        self._scan = scan
        self._available = available
        self._evidence_active = evidence_active
        self._limit = limit

    def _repair_card(self, scope, card_id):
        with self._connect() as db:
            row = db.execute("""SELECT j.* FROM content_card c JOIN job j USING(operation)
                WHERE c.scope=? AND c.id=? AND j.state IN ('committed','failed')""",
                             (scope, card_id)).fetchone()
            card = self._load_card(db, row["operation"]) if row else None
            published = db.execute("SELECT memory FROM publication WHERE operation=? AND visible=1",
                                   (row["operation"],)).fetchone() if row else None
        if not card or not self._source_authorized(row["authorization_ref"], row["principal"]):
            return
        points = self._scan(scope, row["operation"])
        if published and len(points) == 1:
            point = points[0]
            metadata = point.get("metadata") or {}
            if (point.get("indexed", True) and str(point["id"]) == published["memory"]
                    and metadata.get("card_id") == card_id
                    and metadata.get("card_version") == card["version"]
                    and point.get("expiration_date") == card["expires"]):
                return
        with self._connect(True) as db:
            policy = db.execute("SELECT * FROM policy WHERE scope=?", (scope,)).fetchone()
            if (not policy["enabled"] or not self._load_card(db, row["operation"])
                    or db.execute("SELECT 1 FROM tombstone WHERE scope=? AND event IN (?,?)",
                                  (scope, row["event"], row["delivery_ref"])).fetchone()):
                return
            for point in points:
                db.execute("INSERT OR IGNORE INTO publication(scope,memory,operation,direct,visible)"
                           " VALUES (?,?,?,0,0)", (scope, str(point["id"]), row["operation"]))
            db.execute("UPDATE publication SET visible=0 WHERE operation=?", (row["operation"],))
            db.execute("UPDATE policy SET clean=0,retry_at=0 WHERE scope=?", (scope,))
            db.execute("""UPDATE job SET state='pending', body=?, revision=?, attempt=0, available=0
                WHERE operation=? AND state IN ('committed','failed')""",
                       (card["summary"], policy["revision"], row["operation"]))

    def _public_card_snapshot(self, query, parameters):
        return read_snapshot(self._connect, query, parameters)

    async def recommendable_cards(self, scope, topics, *, excluded_targets=(), required_card=None):
        """Rank existing public cards locally without exporting recommendation interests."""
        if not self._available() or scope.kind != "public" or not topics:
            return ()
        target, event = required_card or (None, None)

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND p.visible=1 AND s.enabled=1
                  AND c.url NOT IN (SELECT value FROM json_each(?))
                  AND (? IS NULL OR (c.url=? AND j.event=?))
                ORDER BY c.updated DESC LIMIT 100
            """, (scope.namespace, json.dumps(excluded_targets), target, target, event))

            ranked = []
            for row in rows:
                material = (row["title"] + "\n" + row["summary"] + "\n" + row["excerpts"]).casefold()
                score = sum(topic.casefold() in material for topic in topics[:4])
                # A completion-triggered recommendation already selected the exact public card for the owner's interest.
                if (target is not None or score) and self._is_unexpired(row["expires"]) and self._source_authorized(
                        row["authorization_ref"], row["principal"]):
                    ranked.append((score, row))
            hits = []
            seen = set()
            for _, row in sorted(ranked, key=lambda candidate: -candidate[0]):
                if row["url"] in seen:
                    continue
                hit = self._public_card_evidence(scope, row)
                if hit is not None:
                    hits.append(hit)
                    seen.add(row["url"])
                    if len(hits) >= self._limit():
                        break
            return tuple(hits)

        return await asyncio.to_thread(read)

    def _public_card_evidence(self, scope, row):
        points = self._scan(scope.namespace, row["operation"])
        if not any(point.get("indexed", True) and str(point.get("id")) == row["memory"]
                   and (point.get("metadata") or {}).get("card_version") == row["version"]
                   and (point.get("metadata") or {}).get("card_id") == row["id"]
                   and point.get("expiration_date") == row["expires"] for point in points):
            return None
        _, _, synopsis = row["summary"].partition("\n内容概括：")
        return Evidence(row["memory"], row["title"], row["event"], "content_read", row["occurred"],
                        True, scope.namespace, row["revision"], source_ref=row["url"],
                        card_id=row["id"], card_version=row["version"], synopsis=synopsis or None)

    async def indexed_read(self, scope, source_event, url):
        """Require the active Card and its indexed memory for this exact reading event."""
        if not self._available():
            return False

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND j.event=? AND c.url=? AND j.kind='content_read'
                  AND p.visible=1 AND s.enabled=1
            """, (scope.namespace, source_event, url))
            return any(self._is_unexpired(row["expires"])
                       and self._source_authorized(row["authorization_ref"], row["principal"])
                       and self._public_card_evidence(scope, row) is not None for row in rows)

        return await asyncio.to_thread(read)

    async def exact_card(self, scope, url):
        """Read the published card for this exact URL in a caller-authorized FFA scope."""
        if not self._available():
            return None

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND c.url=? AND j.kind='content_read' AND p.visible=1 AND s.enabled=1
            """, (scope.namespace, url))
            for row in rows:
                if (not self._is_unexpired(row["expires"])
                        or not self._source_authorized(row["authorization_ref"], row["principal"])):
                    continue
                evidence = self._public_card_evidence(scope, row)
                if evidence is not None and self._evidence_active((evidence,)):
                    return {"title": row["title"], "url": row["url"], "summary": row["summary"],
                            "card_id": evidence.card_id, "card_version": evidence.card_version,
                            "memory_id": evidence.memory_id, "synopsis": evidence.synopsis,
                            "provenance": json.loads(row["provenance"]) if row["provenance"] else None}
            return None

        return await asyncio.to_thread(read)

    def related(self, sources, current, query, limit):
        """Select only autonomous, published cards before scoring any content."""
        from fat_fish.memory.reading_recall import platform, rank

        if not self._available():
            return ()
        ranked = []
        for origin, scope in sources.items():
            if scope.kind != "public":
                continue
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND p.visible=1 AND s.enabled=1 AND j.principal=?
                  AND j.kind='content_read' AND c.url<>? AND j.source_ref=c.url
                  AND json_extract(j.authorization_ref,'$[0]')=?
                ORDER BY c.updated DESC LIMIT 100
            """, (scope.namespace, scope.owner, current,
                  "bot-exploration" if origin == "bili" else "xhs-exploration"))
            for row in rows:
                if (platform(row["url"]) == origin and self._is_unexpired(row["expires"])
                        and self._source_authorized(row["authorization_ref"], row["principal"])
                        and (score := rank(query, row))):
                    ranked.append((score, scope, row))
        hits = []
        seen = set()
        for _, scope, row in sorted(ranked, key=lambda item: -item[0])[:20]:
            hit = self._public_card_evidence(scope, row)
            if hit and hit.synopsis not in seen:
                seen.add(hit.synopsis)
                hits.append(hit)
                if len(hits) >= min(limit, self._limit()):
                    break
        return tuple(hits)

    async def daily_read_cards(self, scope, start, end):
        """Read bounded, indexed public experiences within the given calendar interval."""
        if (not self._available() or scope.kind != "public"
                or not 0 <= start < end or end - start > 32 * 86400):
            return ()

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND p.visible=1 AND s.enabled=1 AND j.principal=?
                  AND j.kind='content_read' AND j.occurred>=? AND j.occurred<?
                ORDER BY j.occurred DESC, c.id LIMIT 12
            """, (scope.namespace, scope.owner, start, end))
            hits = []
            for row in rows:
                if (self._is_unexpired(row["expires"]) and self._source_authorized(row["authorization_ref"], row["principal"])
                        and (hit := self._public_card_evidence(scope, row)) is not None):
                    hits.append(hit)
            return tuple(hits)

        return await asyncio.to_thread(read)
