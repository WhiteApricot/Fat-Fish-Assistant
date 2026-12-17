"""Durable FFA publication boundary for the LivingMemory engine."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from inspect import iscoroutinefunction
import json
import logging
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time
from datetime import date, datetime, timezone

from fat_fish.memory.backend import MemoryBackend
from fat_fish.memory.content_cards import ContentCards
from fat_fish.memory.snapshots import read_snapshot
from fat_fish.memory.evidence import Evidence

log = logging.getLogger(__name__)

# Require an actual semantic score even when the engine returns hybrid candidates.
AUTO_RECALL_MIN_COSINE = 0.45


def _key(*values):
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _dashboard_ref(ref):
    if not ref or "dashboard-" not in ref:
        return None
    try:
        fields = json.loads(ref)
    except (ValueError, TypeError):
        return None
    if isinstance(fields, list):
        if len(fields) == 2 and fields[0] == "dashboard-owner":
            return ref, None, False
        if (len(fields) == 4 and fields[0] == "dashboard-correction"
                and all(isinstance(x, str) and x for x in fields[1:3]) and isinstance(fields[3], bool)):
            return tuple(fields[1:])
    return None


def _correction_ref(db, scope, principal, memory, dashboard):
    # Capture the verified source before cleanup removes the old publication.
    old = db.execute("""SELECT j.authorization_ref,p.direct FROM publication p JOIN job j USING(operation)
        WHERE p.scope=? AND p.memory=? AND j.scope=p.scope AND j.principal=? AND j.scope_kind='private'
        AND j.kind IN ('chat','explicit_fact') AND j.state='committed'""",
                     (scope, memory, principal)).fetchone()
    if not old:
        return dashboard
    source, direct = old["authorization_ref"], bool(old["direct"])
    previous = _dashboard_ref(source)
    if previous:
        _, source, direct = previous
    if not _recorded_platform(source, private_only=True):
        return dashboard
    return json.dumps(["dashboard-correction", dashboard, source, direct], separators=(",", ":"))


def _recorded_platform(authorization_ref, *, private_only=False):
    try:
        reference = json.loads(authorization_ref)
        if not isinstance(reference, list):
            return None
        bili_evidence = (len(reference) == 5 and not private_only
                         and reference[0] in ("bot-exploration", "bot-interaction", "owner-bili-evidence")
                         and all(isinstance(field, str) and field for field in reference)
                         and reference[1].isascii() and reference[1].isdigit())
        if not bili_evidence and len(reference) != 2:
            return None
        room = json.loads(reference[3] if bili_evidence else reference[0])
    except (TypeError, ValueError):
        return None
    if not isinstance(room, list) or len(room) != 6 or not all(isinstance(value, str) for value in room):
        return None
    platform, _, _, kind, _, _ = room
    if bili_evidence:
        return "bilibili" if kind == "private" and platform in {"qq", "lark", "bilibili"} else None
    if private_only and kind != "private":
        return None
    return platform if kind in {"private", "group"} and platform in {"qq", "lark", "bilibili"} else None


@dataclass(frozen=True)
class Scope:
    tenant: str
    bot: str
    kind: str
    owner: str

    @property
    def namespace(self):
        if self.kind not in {"private", "group", "public", "work"} or not all(
            (self.tenant, self.bot, self.owner)
        ):
            raise ValueError("Invalid memory scope")
        return _key(self.tenant, self.bot, self.kind, self.owner)


@dataclass(frozen=True)
class ContentCard:
    title: str
    summary: str
    url: str
    expires: str | None = None
    excerpts: tuple[str, ...] = ()
    provenance: dict | None = None


@dataclass(frozen=True)
class SourceEvent:
    event_id: str
    scope: Scope
    text: str
    principal: str
    source_kind: str = "chat"
    role: str = "user"
    occurred_at: float | None = None
    schema_version: int = 1
    source_ref: str | None = None
    delivery_ref: str | None = None
    authorization_ref: str | None = None
    card: ContentCard | None = None
    preserve_card_scopes: tuple[str, ...] = ()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_setup (
    id INTEGER PRIMARY KEY CHECK(id=1)
);
CREATE TABLE IF NOT EXISTS policy (
    scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0, clean INTEGER NOT NULL DEFAULT 1,
    retry_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS job (
    operation TEXT PRIMARY KEY, scope TEXT NOT NULL, event TEXT NOT NULL,
    principal TEXT NOT NULL, scope_kind TEXT NOT NULL, kind TEXT NOT NULL,
    occurred REAL, source_ref TEXT, delivery_ref TEXT, authorization_ref TEXT,
    body TEXT NOT NULL, digest TEXT NOT NULL, revision INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempt INTEGER NOT NULL DEFAULT 0,
    available REAL NOT NULL DEFAULT 0, receipt TEXT, replaces TEXT,
    UNIQUE(scope,event)
);
CREATE INDEX IF NOT EXISTS job_schedule ON job(state,available);
CREATE TABLE IF NOT EXISTS publication (
    scope TEXT NOT NULL, memory TEXT NOT NULL, operation TEXT NOT NULL,
    direct INTEGER NOT NULL, visible INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(scope,memory)
);
CREATE INDEX IF NOT EXISTS publication_operation ON publication(operation);
CREATE TABLE IF NOT EXISTS scope_grant (
    scope TEXT NOT NULL, recipient TEXT NOT NULL, purpose TEXT NOT NULL,
    actor TEXT NOT NULL, tenant TEXT NOT NULL, bot TEXT NOT NULL,
    PRIMARY KEY(scope,recipient,purpose)
);
CREATE INDEX IF NOT EXISTS scope_grant_recipient ON scope_grant(recipient,purpose);
CREATE TABLE IF NOT EXISTS content_card (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
    summary TEXT NOT NULL, expires TEXT, version INTEGER NOT NULL,
    operation TEXT NOT NULL UNIQUE, created REAL NOT NULL, updated REAL NOT NULL,
    excerpts TEXT NOT NULL, provenance TEXT
);
CREATE TABLE IF NOT EXISTS tombstone (
    scope TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(scope,event)
);
"""


def initialize_governance(path, *, scope_policies=None, scope_grants=()):
    """Create the new ledger and optionally initialize its current permission controls once."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=.2)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "provenance" not in {column[1] for column in db.execute("PRAGMA table_info(content_card)")}:
                db.execute("ALTER TABLE content_card ADD COLUMN provenance TEXT")
            if scope_policies is not None:
                if not db.execute("INSERT OR IGNORE INTO control_setup VALUES (1)").rowcount:
                    return
                db.executemany("INSERT INTO policy(scope,enabled) VALUES (?,?)", scope_policies)
                db.executemany("INSERT INTO scope_grant(scope,recipient,purpose,actor,tenant,bot) "
                               "VALUES (?,?,?,?,?,?)", scope_grants)


class MemoryRuntime:
    def __init__(self, path, backend_factory: Callable[[], MemoryBackend | Awaitable[MemoryBackend]], *,
                 recall_timeout=.25, top_k=5,
                 scope_limit=3, token_budget=600, queue_limit=256, recall_parallel=10,
                 authorize_source: Callable[[str, str], bool] | None = None, allow_cards=True,
                 cutover_at: float | None = None, group_default: Callable[[Scope], bool] | None = None):
        if min(top_k, scope_limit, token_budget, queue_limit, recall_parallel) < 1 or recall_timeout <= 0:
            raise ValueError("Invalid memory runtime limits")
        if cutover_at is not None and (type(cutover_at) not in (int, float) or not math.isfinite(cutover_at)
                                       or cutover_at <= 0):
            raise ValueError("Invalid memory cutover timestamp")
        self.path = Path(path)
        self.factory = backend_factory
        self.recall_timeout = recall_timeout
        self.top_k = top_k
        self.scope_limit = scope_limit
        self.token_budget = token_budget
        self.queue_limit = queue_limit
        self.recall_parallel = recall_parallel
        self.authorize_source = authorize_source
        self.allow_cards = allow_cards
        self.group_default = group_default
        self.cutover_at = cutover_at
        self.backend: MemoryBackend | None = None
        self.worker = None
        self.readers = set()
        self.wake = asyncio.Event()
        self.stopping = False
        self._write_lock = Lock()
        self.card_repairs = set()
        self.cards = ContentCards(
            connect=lambda *args: self._db(*args), load_card=self._card, is_unexpired=self._unexpired,
            source_authorized=self._source_allowed, scan=self._scan_cards,
            available=lambda: self.ready and self.allow_cards,
            evidence_active=self.evidence_active_now, limit=lambda: self.top_k,
        )

    def _scan_cards(self, scope, operation):
        return self.backend.scan(scope, operation)

    @contextmanager
    def _db(self, write=False):
        with self._write_lock if write else nullcontext():
            with closing(sqlite3.connect(self.path, timeout=.2)) as db, db:
                db.row_factory = sqlite3.Row
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def _init(self):
        initialize_governance(self.path)
        # Only upgrade legacy corrections with an intact exact publication link.
        with self._db(True) as db:
            rows = db.execute("""SELECT j.* FROM job j JOIN publication p
                ON p.scope=j.scope AND p.memory=j.replaces
                WHERE j.scope_kind='private' AND j.kind='chat' AND j.authorization_ref LIKE '%dashboard-owner%'
                AND j.state IN ('committed','pending','applying','receipt') ORDER BY j.rowid""").fetchall()
            for row in rows:
                auth = row["authorization_ref"]
                if _dashboard_ref(auth) == (auth, None, False):
                    ref = _correction_ref(db, row["scope"], row["principal"], row["replaces"], auth)
                    if ref != auth:
                        db.execute("UPDATE job SET authorization_ref=? WHERE operation=?", (ref, row["operation"]))

    async def start(self):
        if self.worker is not None:
            return
        if iscoroutinefunction(self.factory):
            self.backend = await self.factory()
        else:
            self.backend = await asyncio.to_thread(self.factory)
        try:
            await asyncio.to_thread(self._init)
        except BaseException:
            await asyncio.to_thread(self.backend.close)
            self.backend = None
            raise
        self.stopping = False
        self.worker = asyncio.create_task(self._work())

    async def close(self):
        self.stopping = True
        self.wake.set()
        if self.worker is not None:
            await self.worker
            self.worker = None
        await asyncio.gather(*self.readers, return_exceptions=True)
        if self.backend is not None:
            await asyncio.to_thread(self.backend.close)
            self.backend = None

    @property
    def ready(self):
        return self.backend is not None and not self.stopping

    async def submit(self, event: SourceEvent):
        return await self._offer(event, None)

    async def correct(self, scope: Scope, memory_id: str, event: SourceEvent, *, expected_revision=None):
        if (scope != event.scope or not memory_id or event.role != "confirmed"
                or event.source_kind != "chat" or not event.source_ref):
            return "denied"
        return await self._offer(event, memory_id, expected_revision)

    async def _offer(self, event, replaces, expected_revision=None):
        if self.backend is None or self.stopping:
            return "busy"
        if self.cutover_at is not None and (type(event.occurred_at) not in (int, float)
                                            or not math.isfinite(event.occurred_at)
                                            or event.occurred_at < self.cutover_at):
            return "denied"
        if (event.schema_version != 1 or event.source_kind not in {"chat", "explicit_fact", "public_activity", "work", "content_read", "content_feedback"}
                or event.role not in {"user", "confirmed"}
                or not all((event.event_id, event.principal, event.text.strip()))
                or len(event.text) > 6000
                or (event.authorization_ref and len(event.authorization_ref) > 2048)
                or (event.source_kind != "chat" and not event.source_ref)
                or (event.source_kind == "explicit_fact" and (event.role != "confirmed" or not event.authorization_ref))
                or (event.source_kind in {"chat", "explicit_fact"} and event.scope.kind not in {"private", "group"})
                or (event.scope.kind == "private" and event.scope.owner != event.principal)
                or (event.source_kind == "public_activity" and event.scope.kind != "public")
                or (event.source_kind == "content_read" and event.scope.kind not in {"private", "group", "public"})
                or (event.source_kind == "content_feedback" and (event.scope.kind != "private" or event.role != "confirmed"))
                or (event.source_kind == "work" and event.scope.kind != "work")):
            return "denied"
        if event.card is not None:
            from fat_fish.integrations.web_search import public_url
            from fat_fish.memory.experience import contains_secret
            from urllib.parse import urlsplit

            card = event.card
            from fat_fish.external_platform.bili_card_evidence import card_provenance

            if (not self.allow_cards or event.role != "confirmed" or event.source_kind != "content_read"
                    or not event.delivery_ref or event.source_ref != card.url
                    or not event.authorization_ref or not public_url(card.url)
                    or urlsplit(card.url).query or urlsplit(card.url).fragment
                    or len(card.url) > 500 or len(card.title.encode()) > 640 or len(card.summary.encode()) > 1024
                    or event.text != card.summary or not card.summary.strip()
                    or len(card.excerpts) > 3 or sum(len(item.encode()) for item in card.excerpts) > 512
                    or contains_secret([card.title, card.summary, *card.excerpts])
                    or (card.provenance is not None
                        and card_provenance(card.provenance, card.url, event.scope.kind) != card.provenance)
                    or not self._unexpired(card.expires)):
                return "denied"
        elif event.source_kind == "content_read":
            return "denied"
        receipt = await asyncio.to_thread(self._submit, event, replaces, expected_revision)
        self.wake.set()
        return receipt

    def _submit(self, event, replaces=None, expected_revision=None):
        if event.scope.kind == "group" and self.group_default and not self._group_enabled(event.scope):
            return "denied"
        scope = event.scope.namespace
        digest = _key(event.text, event.principal, event.source_kind, event.role, event.source_ref, event.authorization_ref, replaces, vars(event.card) if event.card else None)
        if event.card is None:
            digest = _key(event.text, event.principal, event.source_kind, event.role,
                          event.source_ref, event.authorization_ref, replaces)
        if not self._source_allowed(event.authorization_ref, event.principal):
            return "denied"
        with self._db(True) as db:
            db.execute("INSERT OR IGNORE INTO policy(scope,enabled) VALUES (?,?)", (scope, event.scope.kind != "group"))
            policy = db.execute("SELECT * FROM policy WHERE scope=?", (scope,)).fetchone()
            if not policy["enabled"] or db.execute(
                "SELECT 1 FROM tombstone WHERE scope=? AND event IN (?,?)", (scope, event.event_id, event.delivery_ref)
            ).fetchone():
                return "denied"
            row = db.execute("SELECT digest FROM job WHERE scope=? AND event=?", (scope, event.event_id)).fetchone()
            if row:
                return "duplicate" if row["digest"] == digest else "denied"
            if expected_revision is not None and (
                    expected_revision != policy["revision"] or db.execute(
                        "SELECT 1 FROM job WHERE scope=? AND replaces=? AND state IN ('pending','applying','receipt')",
                        (scope, replaces)).fetchone()):
                return "conflict"
            if replaces is not None and not self._can_correct(db, scope, replaces, event.principal):
                return "denied"
            if db.execute("SELECT count(*) FROM job WHERE state IN ('pending','applying','receipt')").fetchone()[0] >= self.queue_limit:
                return "busy"
            operation = _key(scope, event.event_id, self.cutover_at)
            if event.card is not None:
                card = event.card
                # Check inside the same write transaction, including an in-flight full read.
                if event.preserve_card_scopes and db.execute("""
                    SELECT 1 FROM content_card c JOIN job j USING(operation)
                    LEFT JOIN publication p USING(operation)
                    WHERE c.url=? AND c.scope IN (SELECT value FROM json_each(?))
                    AND (p.visible=1 OR j.state IN ('pending','applying','receipt')) LIMIT 1
                """, (card.url, json.dumps(event.preserve_card_scopes))).fetchone():
                    return "duplicate"
                card_id = _key(scope, "web", card.url, self.cutover_at)
                excerpts = json.dumps(card.excerpts, ensure_ascii=False)
                provenance = json.dumps(card.provenance, ensure_ascii=False, sort_keys=True) if card.provenance else None
                previous = db.execute("SELECT * FROM content_card WHERE id=?", (card_id,)).fetchone()
                if previous:
                    committed = db.execute("""SELECT 1 FROM publication WHERE
                        operation=? AND visible=1""", (previous["operation"],)).fetchone()
                    if committed and (previous["title"], previous["summary"], previous["expires"],
                                      previous["excerpts"], previous["provenance"]) == (
                                          card.title, card.summary, card.expires, excerpts, provenance):
                        return "duplicate"
                    if db.execute("SELECT 1 FROM job WHERE operation=? AND state IN ('applying','receipt')",
                                  (previous["operation"],)).fetchone():
                        return "busy"
                    db.execute("UPDATE publication SET visible=0 WHERE operation=?", (previous["operation"],))
                    db.execute("UPDATE policy SET clean=0,retry_at=0 WHERE scope=?", (scope,))
                now = time.time()
                db.execute("""INSERT INTO content_card VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET title=excluded.title,summary=excluded.summary,
                    expires=excluded.expires,version=excluded.version,operation=excluded.operation,
                    updated=excluded.updated,excerpts=excluded.excerpts,provenance=excluded.provenance""",
                           (card_id, scope, card.url, card.title, card.summary, card.expires,
                            previous["version"] + 1 if previous else 1, operation, now, now, excerpts, provenance))
            authorization = event.authorization_ref
            if replaces and event.scope.kind == "private" and _dashboard_ref(authorization):
                authorization = _correction_ref(db, scope, event.principal, replaces, authorization)
            db.execute("""INSERT INTO job(operation,scope,event,principal,scope_kind,kind,occurred,source_ref,delivery_ref,authorization_ref,body,digest,revision,replaces)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (operation, scope, event.event_id,
                event.principal, event.scope.kind, event.source_kind, event.occurred_at, event.source_ref,
                event.delivery_ref, authorization, event.text,
                digest, policy["revision"], replaces))
            return "accepted"

    @staticmethod
    def _can_correct(db, scope, memory, principal):
        return db.execute("""SELECT 1 FROM publication p JOIN job j USING(operation)
            WHERE p.scope=? AND p.memory=? AND p.visible=1 AND j.principal=? AND j.kind!='content_read'""",
                          (scope, memory, principal)).fetchone() is not None

    def _policy(self, scope):
        rows = read_snapshot(self._db, "SELECT * FROM policy WHERE scope=?", (scope,))
        return rows[0] if rows else None

    async def enabled(self, scope):
        if self.backend is None:
            return False
        if scope.kind == "group" and self.group_default is not None:
            return await asyncio.to_thread(self._group_enabled, scope)
        row = await asyncio.to_thread(self._policy, scope.namespace)
        return scope.kind != "group" if row is None else bool(row["enabled"])

    def _group_enabled(self, scope):
        if not self.group_default(scope):
            return False
        row = self._policy(scope.namespace)
        if row is None:
            # A concurrent explicit off must always win over the initial default.
            with self._db(True) as db:
                db.execute("INSERT OR IGNORE INTO policy(scope,enabled) VALUES (?,1)", (scope.namespace,))
                row = db.execute("SELECT enabled FROM policy WHERE scope=?", (scope.namespace,)).fetchone()
        return bool(row["enabled"])

    async def set_enabled(self, scope, enabled):
        await asyncio.to_thread(self._block, scope, None, None, bool(enabled))
        self.wake.set()

    def _set_grant(self, scope, actor, recipient, purpose, allowed, authorize):
        if not all((actor, recipient)) or scope.kind not in {"public", "work"} or purpose != "private_chat":
            raise ValueError("Invalid cross-scope memory grant")
        if not authorize(actor, scope):
            raise PermissionError("Memory grant requires verified scope authority")
        with self._db(True) as db:
            key = (scope.namespace, recipient, purpose)
            if allowed:
                db.execute("INSERT OR IGNORE INTO scope_grant VALUES (?,?,?,?,?,?)", (*key, actor, scope.tenant, scope.bot))
            else:
                removed = db.execute("DELETE FROM scope_grant WHERE scope=? AND recipient=? AND purpose=?", key)
                if removed.rowcount:
                    db.execute("UPDATE policy SET revision=revision+1 WHERE scope=?", (scope.namespace,))

    async def set_grant(self, scope, actor, recipient, *, purpose="private_chat", allowed,
                        authorize: Callable[[str, Scope], bool]):
        """The trusted source host supplies and verifies the acting principal."""
        await asyncio.to_thread(self._set_grant, scope, actor, recipient, purpose, allowed, authorize)

    async def owns_event(self, scope, event_id, principal):
        def check():
            with self._db() as db:
                return db.execute("SELECT 1 FROM job WHERE scope=? AND (event=? OR delivery_ref=?) AND principal=?",
                                  (scope.namespace, event_id, event_id, principal)).fetchone() is not None
        return self.backend is not None and await asyncio.to_thread(check)

    def visible_revision(self, scope, memory_id):
        with self._db() as db:
            row = db.execute("SELECT revision FROM policy JOIN publication USING(scope) "
                             "WHERE scope=? AND enabled=1 AND memory=? AND visible=1",
                             (scope.namespace, memory_id)).fetchone()
            return None if row is None else row[0]

    async def erase(self, scope, event_id=None, memory_id=None, *, expected_revision=None):
        changed = await asyncio.to_thread(self._block, scope, event_id, memory_id, None, expected_revision)
        if changed is False:
            return "duplicate"
        self.wake.set()
        return "blocked"

    async def erase_publications(self, scope, targets, expected_revision):
        """Atomically block one private page selection or reject the entire stale preview."""
        if scope.kind != "private" or not 1 <= len(targets) <= 20:
            return False

        def block():
            with self._db(True) as db:
                for memory, operation in targets:
                    row = db.execute("""
                        SELECT j.authorization_ref,j.kind FROM publication p
                        JOIN job j USING(operation) JOIN policy s ON s.scope=p.scope
                        WHERE p.scope=? AND p.memory=? AND p.operation=? AND p.visible=1
                        AND j.principal=? AND s.revision=? AND s.enabled=1
                        """, (scope.namespace, memory, operation, scope.owner, expected_revision)).fetchone()
                    if (not row or not row["authorization_ref"]
                            or not self._source_allowed(row["authorization_ref"], scope.owner, strict=True)
                            or row["kind"] == "content_read" and (
                                not self.allow_cards or not self._card(db, operation))):
                        return False
                db.executemany("UPDATE publication SET visible=0 WHERE memory=? AND operation=?", targets)
                db.executemany("DELETE FROM content_card WHERE operation=?", [(op,) for _, op in targets])
                db.execute("UPDATE policy SET revision=revision+1,clean=0,retry_at=0 WHERE scope=?",
                           (scope.namespace,))
            return True

        blocked = await asyncio.to_thread(block)
        if blocked:
            self.wake.set()
        return blocked

    def _block(self, target, event_id, memory_id, enabled, expected_revision=None):
        scope = target.namespace
        default = target.kind != "group" or bool(self.group_default and self.group_default(target))
        with self._db(True) as db:
            if expected_revision is not None and not db.execute(
                    "SELECT 1 FROM policy JOIN publication USING(scope) "
                    "WHERE scope=? AND revision=? AND enabled=1 AND memory=? AND visible=1",
                    (scope, expected_revision, memory_id)).fetchone():
                return False
            if event_id is not None:
                # Delivery and source IDs may coincide. Insert the requested tombstone first.
                if not db.execute("INSERT OR IGNORE INTO tombstone VALUES (?,?)",
                                  (scope, event_id)).rowcount:
                    return False
                db.execute("INSERT OR IGNORE INTO tombstone SELECT scope,event FROM job "
                           "WHERE scope=? AND delivery_ref=?", (scope, event_id))
            db.execute("INSERT OR IGNORE INTO policy(scope,enabled) VALUES (?,?)", (scope, default))
            db.execute("UPDATE policy SET revision=revision+1,clean=0,retry_at=0,enabled=coalesce(?,enabled) WHERE scope=?",
                       (enabled, scope))
            if enabled is not None:
                return
            if memory_id is not None:
                db.execute("UPDATE publication SET visible=0 WHERE scope=? AND memory=?", (scope, memory_id))
                db.execute("DELETE FROM content_card WHERE scope=? AND operation IN "
                           "(SELECT operation FROM publication WHERE scope=? AND memory=?)",
                           (scope, scope, memory_id))
                return
            if event_id is None:
                db.execute("INSERT OR IGNORE INTO tombstone SELECT scope,event FROM job WHERE scope=?", (scope,))
            db.execute("""UPDATE publication SET visible=0 WHERE scope=? AND operation IN
                       (SELECT operation FROM job WHERE scope=? AND (? IS NULL OR event=? OR delivery_ref=?))""",
                       (scope, scope, event_id, event_id, event_id))
            db.execute("DELETE FROM content_card WHERE scope=? AND operation IN "
                       "(SELECT operation FROM job WHERE scope=? AND (? IS NULL OR event=? OR delivery_ref=?))",
                       (scope, scope, event_id, event_id, event_id))
            db.execute("UPDATE job SET body='' WHERE scope=? AND (? IS NULL OR event=? OR delivery_ref=?)", (scope, event_id, event_id, event_id))

    def _next(self):
        with self._db(True) as db:
            row = db.execute("SELECT * FROM job WHERE state IN ('applying','receipt') AND available<=? ORDER BY rowid LIMIT 1",
                             (time.time(),)).fetchone()
            if row:
                return "recover", row
            row = db.execute("SELECT * FROM policy WHERE clean=0 AND retry_at<=? LIMIT 1", (time.time(),)).fetchone()
            if row:
                return "clean", row
            db.execute("""UPDATE job SET state='failed',body='' WHERE state='pending' AND EXISTS
                (SELECT 1 FROM policy p WHERE p.scope=job.scope AND (p.revision!=job.revision OR p.enabled=0))""")
            row = db.execute("""SELECT * FROM job AS candidate WHERE state='pending' AND available<=?
                AND (? OR candidate.kind!='content_read')
                AND EXISTS (SELECT 1 FROM policy WHERE scope=candidate.scope AND clean=1)
                AND NOT EXISTS (SELECT 1 FROM job running WHERE running.scope=candidate.scope
                                AND running.state IN ('applying','receipt'))
                ORDER BY rowid LIMIT 1""", (time.time(), self.allow_cards)).fetchone()
            return ("write", row) if row else (None, None)

    def _persist(self, row):
        with self._db(True) as db:
            db.execute("UPDATE job SET state='applying',attempt=attempt+1 WHERE operation=?",
                       (row["operation"],))

    @staticmethod
    def _ids(points):
        return {str(point["id"]) for point in points}

    def _source_allowed(self, auth_ref, principal, *, strict=False):
        if not auth_ref:
            return True
        if self.authorize_source is None:
            return False
        try:
            dashboard = _dashboard_ref(auth_ref)
            if dashboard and dashboard[1]:
                return bool(self.authorize_source(dashboard[0], principal)
                            and self.authorize_source(dashboard[1], principal))
            return bool(self.authorize_source(auth_ref, principal))
        except Exception as exc:
            if strict:
                raise
            log.warning("Memory source authorization failed: %s", type(exc).__name__)
            return False

    @staticmethod
    def _unexpired(value):
        if value is None:
            return True
        try:
            parsed = date.fromisoformat(value)
            return parsed.isoformat() == value and parsed >= datetime.now(timezone.utc).date()
        except (TypeError, ValueError):
            return False

    def _card(self, db, operation):
        card = db.execute("SELECT * FROM content_card WHERE operation=?", (operation,)).fetchone()
        return card if card and self._unexpired(card["expires"]) else None

    def _allowed(self, row):
        if row["kind"] == "content_read":
            with self._db() as db:
                if self._card(db, row["operation"]) is None:
                    return False
        policy = self._policy(row["scope"])
        return (policy["enabled"] and policy["revision"] == row["revision"]
                and self._source_allowed(row["authorization_ref"], row["principal"], strict=True))

    def _publish(self, row, ids, direct):
        if not self._source_allowed(row["authorization_ref"], row["principal"], strict=True):
            return False
        with self._db(True) as db:
            policy = db.execute("SELECT * FROM policy WHERE scope=?", (row["scope"],)).fetchone()
            if not policy["enabled"] or policy["revision"] != row["revision"]:
                return False
            if row["kind"] == "content_read" and (len(ids) != 1 or not self._card(db, row["operation"])):
                return False
            if row["replaces"] is not None:
                if not ids or not self._can_correct(db, row["scope"], row["replaces"], row["principal"]):
                    return False
                db.execute("UPDATE publication SET visible=0 WHERE scope=? AND memory=?",
                           (row["scope"], row["replaces"]))
                db.execute("UPDATE policy SET revision=revision+1,clean=0,retry_at=0 WHERE scope=?",
                           (row["scope"],))
            db.executemany("INSERT INTO publication(scope,memory,operation,direct) VALUES (?,?,?,?)",
                           [(row["scope"], memory, row["operation"], int(memory in direct)) for memory in ids])
            db.execute("UPDATE job SET state='committed',receipt=NULL,body='' WHERE operation=?",
                       (row["operation"],))
            return True

    @staticmethod
    def _speaker(row):
        if row["scope_kind"] == "group":
            return "speaker-" + _key(row["scope"], row["principal"])[:16]
        return None

    def _quarantine_revoked_sources(self, scope):
        if self.authorize_source is None:
            return False
        with self._db() as db:
            sources = db.execute("""SELECT DISTINCT authorization_ref,principal FROM job
                WHERE scope=? AND state='committed' AND authorization_ref IS NOT NULL""", (scope,)).fetchall()
        revoked = [(scope, row["authorization_ref"], row["principal"]) for row in sources
                   if not self._source_allowed(row["authorization_ref"], row["principal"], strict=True)]
        if not revoked:
            return False
        with self._db(True) as db:
            for key in revoked:
                db.execute("""UPDATE publication SET visible=0 WHERE scope=? AND operation IN
                    (SELECT operation FROM job WHERE scope=? AND authorization_ref=? AND principal=?)""",
                           (scope, *key))
                db.execute("""DELETE FROM content_card WHERE scope=? AND operation IN
                    (SELECT operation FROM job WHERE scope=? AND authorization_ref=? AND principal=?)""",
                           (scope, *key))
                db.execute("""UPDATE job SET state='revoked'
                    WHERE scope=? AND authorization_ref=? AND principal=? AND state='committed'""", key)
            db.execute("UPDATE policy SET clean=0,retry_at=0 WHERE scope=?", (scope,))
        return True

    def _known_facts(self, row):
        scope, principal = row["scope"], row["principal"]
        visible = """SELECT p.memory,j.authorization_ref FROM publication p JOIN job j USING(operation)
                     WHERE p.scope=? AND j.principal=? AND j.kind='chat' AND p.visible=1"""
        with self._db() as db:
            if not db.execute(visible + " LIMIT 1", (scope, principal)).fetchone():
                return []
        try:
            matches = self.backend.search(row["body"], scope, 10)
        except TimeoutError:
            return []
        facts = []
        remaining = 1800
        with self._db() as db:
            for match in matches:
                source = db.execute(visible + " AND p.memory=?",
                                    (scope, principal, str(match["id"]))).fetchone()
                fact = match.get("memory")
                if (source and fact and len(fact) <= remaining
                        and self._source_allowed(source["authorization_ref"], principal)):
                    facts.append(fact)
                    remaining -= len(fact)
        return facts

    def _write(self, row):
        scope, operation = row["scope"], row["operation"]
        if not self._allowed(row):
            with self._db(True) as db:
                db.execute("UPDATE job SET state='failed',body='' WHERE operation=?", (operation,))
            return
        if self._quarantine_revoked_sources(scope):
            return
        self._persist(row)
        if not self._allowed(row):
            return
        body = row["body"]
        speaker = self._speaker(row)
        messages = [{"role": "user", "content": body}]
        if row["kind"] == "content_read":
            with self._db() as db:
                card = self._card(db, operation)
            if card is None:
                return
            metadata = {"card_id": card["id"], "card_version": card["version"]}
            result = self.backend.add([{"role": "user", "content": card["summary"]}],
                                      scope, operation, infer=False, metadata=metadata,
                                      expiration_date=card["expires"])
        elif row["replaces"] is not None or row["kind"] in {"public_activity", "content_feedback", "explicit_fact"}:
            result = self.backend.add(messages, scope, operation, infer=False)
        else:
            metadata = {"ffa_speaker": speaker} if speaker else {}
            known_facts = self._known_facts(row)
            if not self._allowed(row):
                return
            if known_facts:
                metadata["ffa_known_facts"] = known_facts
            result = self.backend.add(messages, scope, operation, metadata=metadata or None)
        ids = self._ids(result)
        points = self.backend.scan(scope, operation)
        if ids != self._ids(points) or any(not point.get("indexed", True) for point in points):
            raise RuntimeError("Incomplete memory operation")
        if row["kind"] == "content_read" and (len(points) != 1 or any(
                points[0].get("metadata", {}).get(key) != value for key, value in metadata.items()
        ) or points[0].get("expiration_date") != card["expires"]):
            raise RuntimeError("Invalid content publication")
        direct = {str(item["id"]) for item in result if item.get("memory") and item["memory"] in row["body"]}
        if row["replaces"] is not None:
            if len(ids) != 1:
                raise RuntimeError("Correction did not produce exactly one replacement")
            direct = ids
        with self._db(True) as db:
            db.execute("UPDATE job SET state='receipt',receipt=? WHERE operation=?",
                       (json.dumps([sorted(ids), sorted(direct)]), operation))
        self._publish(row, ids, direct)

    def _recover(self, row):
        scope, operation = row["scope"], row["operation"]
        allowed = self._allowed(row)
        points = self.backend.scan(scope, operation)
        if row["state"] == "receipt" and allowed:
            ids, direct = json.loads(row["receipt"])
            if set(ids) == self._ids(points) and all(point.get("indexed", True) for point in points):
                if self._publish(row, ids, direct):
                    return
        for point in points:
            self.backend.delete(str(point["id"]), scope)
        if self.backend.scan(scope, operation):
            raise RuntimeError("Incomplete memory operation cleanup")
        retry = row["attempt"] < 3 and self._allowed(row)
        with self._db(True) as db:
            db.execute("""UPDATE job SET state=?,available=?,receipt=NULL,
                        body=CASE WHEN ? THEN body ELSE '' END WHERE operation=?""",
                       ("pending" if retry else "failed", time.time() + row["attempt"], retry, operation))

    def _clean(self, policy):
        scope = policy["scope"]
        with self._db() as db:
            hidden = db.execute("SELECT memory FROM publication WHERE scope=? AND visible=0", (scope,)).fetchall()
        existing = self._ids(self.backend.scan(scope))
        for item in hidden:
            if item["memory"] in existing and not self.backend.delete(item["memory"], scope):
                raise RuntimeError("Incomplete memory deletion")
        self.backend.clear_context(scope)
        with self._db(True) as db:
            db.executemany("DELETE FROM publication WHERE scope=? AND memory=? AND visible=0",
                           [(scope, item["memory"]) for item in hidden])
            db.execute("UPDATE policy SET clean=1 WHERE scope=? AND revision=?", (scope, policy["revision"]))

    def _defer_recovery(self, operation):
        with self._db(True) as db:
            db.execute("UPDATE job SET available=? WHERE operation=?", (time.time() + 5, operation))

    def _defer_cleanup(self, policy):
        with self._db(True) as db:
            db.execute("UPDATE policy SET retry_at=? WHERE scope=? AND revision=?",
                       (time.time() + 5, policy["scope"], policy["revision"]))

    def request_card_repair(self, scope, card_id):
        if not self.ready or not self.allow_cards or self.stopping or len(self.card_repairs) >= 16:
            return False
        self.card_repairs.add((scope.namespace, card_id))
        self.wake.set()
        return True

    def _repair_card(self, scope, card_id):
        return self.cards._repair_card(scope, card_id)

    async def _work(self):
        actions = {"write": self._write, "recover": self._recover, "clean": self._clean}
        while not self.stopping:
            self.wake.clear()
            action = None
            try:
                action, row = await asyncio.to_thread(self._next)
                if action:
                    await asyncio.to_thread(actions[action], row)
                    continue
                if self.card_repairs:
                    scope, card_id = self.card_repairs.pop()
                    await asyncio.to_thread(self._repair_card, scope, card_id)
                    continue
            except Exception as exc:
                log.warning("Memory worker error: %s", type(exc).__name__)
                if action in {"recover", "clean"}:
                    try:
                        if action == "recover":
                            await asyncio.to_thread(self._defer_recovery, row["operation"])
                        else:
                            await asyncio.to_thread(self._defer_cleanup, row)
                    except sqlite3.Error:
                        log.warning("Memory recovery delay could not be persisted")
                await asyncio.sleep(.25)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=.5)
            except TimeoutError:
                continue

    def _source_candidates(self, db, scope, query, points, deadline):
        """URL fragments are not indexed in the LivingMemory summary text."""
        term = query.strip().lower()
        if not self.allow_cards or not term.isascii() or len(term) < 6 or any(c.isspace() for c in term):
            return points
        links = db.execute("""SELECT c.operation, p.memory FROM content_card c
            JOIN publication p ON p.operation=c.operation AND p.scope=c.scope
            WHERE p.visible=1 AND c.scope=? AND instr(lower(c.url),?)>0
            ORDER BY c.updated DESC LIMIT ?""", (scope, term, self.top_k)).fetchall()
        if not links:
            return points
        remaining = {str(item["id"]): item for item in points}
        matches = []
        for operation, memory in links:
            if time.monotonic() >= deadline:
                break
            if memory in remaining:
                matches.append(remaining.pop(memory))
            else:
                # Verify the point still exists in the scoped backend. Policy,
                # source, active version and expiry are checked in _read.
                matches.extend(item for item in self.backend.scan(scope, operation)
                               if str(item["id"]) == memory and item.get("indexed", True))
        return [*matches, *remaining.values()]

    def _read(self, query, direct_scopes, principal, purpose, tenant, bot, deadline, keywords, automatic, readings=()):
        with self._db() as db:
            shared = db.execute("""SELECT scope FROM scope_grant WHERE recipient=? AND purpose=? AND tenant=? AND bot=?
                ORDER BY scope LIMIT ?""", (principal, purpose, tenant, bot, self.scope_limit)).fetchall()
        scopes = tuple(dict.fromkeys((*direct_scopes, *(row["scope"] for row in shared))))[:self.scope_limit]
        # Separate bounded reader namespaces from user grants. Only content
        # cards may cross this boundary, never Bot interaction or user records.
        if readings:
            with self._db() as db:
                readings = tuple(name for name in readings if db.execute(
                    "SELECT 1 FROM publication WHERE scope=? AND visible=1 LIMIT 1", (name,)).fetchone())
            # Prefer the current Bot copy over a legacy user-owned card for
            # the same URL, but only after that copy qualifies for this query.
            wants_read = keywords or any(word in query for word in (
                "读过", "看过", "读了", "看了", "网页", "视频", "动态", "字幕", "阅读", "链接"))
            if wants_read:
                scopes = tuple(dict.fromkeys((*readings, *scopes)))
            else:
                scopes = tuple(dict.fromkeys((*direct_scopes, *readings, *scopes)))
        evidence = []
        counts = dict(candidates=0, low_relevance=0, unavailable=0)
        scores = []
        # A UTF-8 byte is a conservative upper bound for text tokens. Hosts also budget prompt markup.
        remaining = self.token_budget
        # Direct scopes precede grants. Suppress only a matching read receipt
        # after its private card has actually qualified for this answer.
        private_reads = set()
        for scope in scopes:
            if time.monotonic() >= deadline or len(evidence) >= self.top_k:
                break
            policy = self._policy(scope)
            if not policy or not policy["enabled"]:
                continue
            search = self.backend.search_keywords if keywords else self.backend.search
            try:
                points = search(query, scope, self.top_k)
            except TimeoutError:
                if keywords and evidence:
                    break
                raise
            recipient = None if scope in direct_scopes or scope in readings else principal
            with self._db() as db:
                if recipient is not None and not self._granted(db, scope, recipient, purpose):
                    continue
                if keywords and not automatic:
                    points = self._source_candidates(db, scope, query, points, deadline)
                for item in points:
                    counts["candidates"] += 1
                    score = item.get("score")
                    semantic = (item.get("score_details") or {}).get("semantic_score")
                    finite = type(semantic) in (int, float) and math.isfinite(semantic) and -1 <= semantic <= 1
                    scores.append(round(semantic, 3) if finite else None)
                    if automatic and (not finite or semantic < AUTO_RECALL_MIN_COSINE):
                        counts["low_relevance"] += 1
                        continue
                    row = db.execute("""SELECT j.event,j.kind,j.occurred,j.scope,j.scope_kind,j.principal,j.source_ref,j.authorization_ref,j.replaces,p.operation,p.direct,s.revision FROM publication p
                        JOIN job j USING (operation) JOIN policy s ON s.scope=p.scope
                        WHERE p.scope=? AND p.memory=? AND p.visible=1 AND s.enabled=1 AND s.revision=?""",
                        (scope, str(item["id"]), policy["revision"])).fetchone()
                    if scope in readings and (not row or row["kind"] != "content_read"):
                        continue
                    value = item.get("memory", "")
                    if (not row or not value or (row["kind"] != "content_read" and len(value.encode()) > remaining)
                            or (row["kind"] != "content_read" and any(word not in value.casefold() for word in keywords))
                            or not self._source_allowed(row["authorization_ref"], row["principal"])):
                        continue
                    if (row["kind"] == "public_activity" and row["scope_kind"] == "public"
                            and row["source_ref"] in private_reads and value.startswith("已阅读公开网页：")
                            and len(value.splitlines()) == 1):
                        continue
                    card = None
                    if row["kind"] == "content_read":
                        if row["source_ref"] in private_reads:
                            continue
                        if not self.allow_cards:
                            continue
                        card = self._card(db, row["operation"])
                        metadata = item.get("metadata") or {}
                        if (not card or metadata.get("card_id") != card["id"]
                                or metadata.get("card_version") != card["version"]
                                or item.get("expiration_date") != card["expires"]):
                            continue
                        value = f'{card["title"]}\n{card["summary"]}\n{card["url"]}'.strip()
                        if len(value.encode()) > remaining:
                            from .experience import fit_summary
                            suffix = "\n" + card["url"]
                            prefix = card["title"] + "\n"
                            if len((prefix + suffix).encode()) + 60 > remaining:
                                prefix = ""
                            if len(suffix.encode()) + 30 > remaining:
                                suffix = ""
                            value = prefix + fit_summary(card["summary"], remaining - len((prefix + suffix).encode())) + suffix
                        excerpts = [part for part in json.loads(card["excerpts"]) if part and part not in value]
                        terms = query.casefold().split()
                        excerpt = next((part for part in excerpts if any(term in part.casefold() for term in terms)), "")
                        # A natural follow-up often contains no whitespace or literal
                        # quote. The card already passed the semantic threshold.
                        if not excerpt and automatic and excerpts:
                            excerpt = excerpts[0]
                        if excerpt:
                            addition = ("\n摘录：" if automatic else "\n") + excerpt
                            if len((value + addition).encode()) <= remaining:
                                value += addition
                            elif automatic and len((card["summary"] + addition).encode()) <= remaining:
                                value = card["summary"] + addition
                        if (not value or len(value.encode()) > remaining or time.monotonic() >= deadline
                                or any(word not in value.casefold() for word in keywords)):
                            continue
                    direct = bool(row["direct"])
                    source = row["authorization_ref"]
                    correction = _dashboard_ref(source) if row["replaces"] else None
                    source_direct = direct
                    if correction:
                        _, source, source_direct = correction
                    extraction_platform = None
                    if not source_direct and row["kind"] == "chat" and row["scope_kind"] == "private":
                        extraction_platform = _recorded_platform(source, private_only=True)
                    evidence.append(Evidence(str(item["id"]), value, row["event"], row["kind"], row["occurred"],
                                             direct, scope, row["revision"],
                                             self._speaker(row) if card is None else None, row["source_ref"],
                                             recipient, purpose if recipient else None,
                                             card["id"] if card else None, card["version"] if card else None,
                                             score if type(score) in (int, float) and math.isfinite(score) else None,
                                             semantic if finite else None,
                                             recorded_platform=_recorded_platform(source) if source_direct and scope not in readings else None,
                                             extraction_platform=extraction_platform,
                                             dashboard_corrected=bool(correction)))
                    if card is not None and recipient is None:
                        private_reads.add(card["url"])
                    remaining -= len(value.encode())
                    if len(evidence) >= self.top_k:
                        break
        counts["unavailable"] = counts["candidates"] - counts["low_relevance"] - len(evidence)
        log.debug("Memory recall automatic=%s counts=%s cosine=%s eligible=%d",
                  automatic, counts, scores, len(evidence))
        return evidence

    @staticmethod
    def _granted(db, scope, recipient, purpose):
        return db.execute("SELECT 1 FROM scope_grant WHERE scope=? AND recipient=? AND purpose=?",
                          (scope, recipient, purpose)).fetchone() is not None

    async def recall(self, query, scopes, *, principal=None, purpose=None, require_keywords=False, automatic=False, reading_scopes=()):
        if not query:
            return []
        if self.backend is None or self.stopping or len(self.readers) >= self.recall_parallel:
            if require_keywords:
                raise RuntimeError("Keyword search unavailable")
            return []
        direct_scopes = tuple(dict.fromkeys(scopes))[:self.scope_limit]
        keys = tuple(scope.namespace for scope in direct_scopes)
        readings = tuple(scope.namespace for scope in reading_scopes[:3]
                         if self.allow_cards and direct_scopes and scope not in direct_scopes
                         and (scope.tenant, scope.bot) == (direct_scopes[0].tenant, direct_scopes[0].bot))
        private_scope = next((scope for scope in direct_scopes if scope.kind == "private"
                              and scope.owner == principal), None)
        tenant = private_scope.tenant if private_scope and purpose == "private_chat" else None
        bot = private_scope.bot if tenant is not None else None
        # Explicit searches visit direct and granted scopes serially. Keep the
        # short automatic prompt budget independent of user-requested searches.
        deadline = time.monotonic() + (3.0 if require_keywords else self.recall_timeout)
        query = query[:6000]
        keywords = tuple(query.casefold().split()) if require_keywords else ()
        task = asyncio.create_task(asyncio.to_thread(
            self._read, query, keys, principal, purpose, tenant, bot, deadline, keywords, automatic, readings))
        self.readers.add(task)
        task.add_done_callback(self._finish_read)
        try:
            return await asyncio.wait_for(asyncio.shield(task), max(0, deadline - time.monotonic()))
        except Exception:
            if require_keywords:
                raise
            return []

    def _finish_read(self, task):
        self.readers.discard(task)
        if not task.cancelled():
            task.exception()


    async def recommendable_cards(self, scope, topics, *, excluded_targets=(), required_card=None):
        return await self.cards.recommendable_cards(
            scope, topics, excluded_targets=excluded_targets, required_card=required_card,
        )

    async def indexed_read(self, scope, source_event, url):
        return await self.cards.indexed_read(scope, source_event, url)

    async def exact_card(self, scope, url):
        return await self.cards.exact_card(scope, url)

    async def daily_read_cards(self, scope, start, end):
        return await self.cards.daily_read_cards(scope, start, end)

    async def evidence_active(self, evidence):
        return await asyncio.to_thread(self.evidence_active_now, evidence)

    def evidence_active_now(self, evidence):
        with self._db() as db:
            for entry in evidence:
                if entry.recipient is not None and not self._granted(db, entry.scope, entry.recipient, entry.purpose):
                    return False
                row = db.execute("""SELECT j.authorization_ref,j.principal,j.kind,p.operation FROM publication p
                    JOIN policy s USING(scope) JOIN job j USING(operation)
                    WHERE p.scope=? AND p.memory=? AND p.visible=1 AND s.enabled=1 AND s.revision=?""",
                    (entry.scope, entry.memory_id, entry.revision)).fetchone()
                if not row or not self._source_allowed(row["authorization_ref"], row["principal"]):
                    return False
                if row["kind"] == "content_read":
                    if not self.allow_cards:
                        return False
                    card = self._card(db, row["operation"])
                    if not card or (card["id"], card["version"]) != (entry.card_id, entry.card_version):
                        return False
            return True
