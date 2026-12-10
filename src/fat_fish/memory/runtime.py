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

log = logging.getLogger(__name__)

# Require an actual semantic score even when the engine returns hybrid candidates.
AUTO_RECALL_MIN_COSINE = 0.45


def _key(*values):
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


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


@dataclass(frozen=True)
class Evidence:
    memory_id: str
    text: str
    event_id: str
    source_kind: str
    occurred_at: float | None
    direct: bool
    scope: str
    revision: int
    speaker: str | None = None
    source_ref: str | None = None
    recipient: str | None = None
    purpose: str | None = None
    card_id: str | None = None
    card_version: int | None = None
    score: float | None = None
    semantic_score: float | None = None
    synopsis: str | None = None
    recorded_platform: str | None = None
    extraction_platform: str | None = None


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
                 cutover_at: float | None = None):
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
        self.cutover_at = cutover_at
        self.backend: MemoryBackend | None = None
        self.worker = None
        self.readers = set()
        self.wake = asyncio.Event()
        self.stopping = False
        self._write_lock = Lock()
        self.card_repairs = set()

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

    async def correct(self, scope: Scope, memory_id: str, event: SourceEvent):
        if (scope != event.scope or not memory_id or event.role != "confirmed"
                or event.source_kind != "chat" or not event.source_ref):
            return "denied"
        return await self._offer(event, memory_id)

    async def _offer(self, event, replaces):
        if self.backend is None or self.stopping:
            return "busy"
        if self.cutover_at is not None and (type(event.occurred_at) not in (int, float)
                                            or not math.isfinite(event.occurred_at)
                                            or event.occurred_at < self.cutover_at):
            return "denied"
        if (event.schema_version != 1 or event.source_kind not in {"chat", "public_activity", "work", "content_read", "content_feedback"}
                or event.role not in {"user", "confirmed"}
                or not all((event.event_id, event.principal, event.text.strip()))
                or len(event.text) > 6000
                or (event.authorization_ref and len(event.authorization_ref) > 2048)
                or (event.source_kind != "chat" and not event.source_ref)
                or (event.source_kind == "chat" and event.scope.kind not in {"private", "group"})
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
        receipt = await asyncio.to_thread(self._submit, event, replaces)
        self.wake.set()
        return receipt

    def _submit(self, event, replaces=None):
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
            if replaces is not None and not self._can_correct(db, scope, replaces, event.principal):
                return "denied"
            if db.execute("SELECT count(*) FROM job WHERE state IN ('pending','applying','receipt')").fetchone()[0] >= self.queue_limit:
                return "busy"
            operation = _key(scope, event.event_id, self.cutover_at)
            if event.card is not None:
                card = event.card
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
            db.execute("""INSERT INTO job(operation,scope,event,principal,scope_kind,kind,occurred,source_ref,delivery_ref,authorization_ref,body,digest,revision,replaces)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (operation, scope, event.event_id,
                event.principal, event.scope.kind, event.source_kind, event.occurred_at, event.source_ref,
                event.delivery_ref, event.authorization_ref, event.text,
                digest, policy["revision"], replaces))
            return "accepted"

    @staticmethod
    def _can_correct(db, scope, memory, principal):
        return db.execute("""SELECT 1 FROM publication p JOIN job j USING(operation)
            WHERE p.scope=? AND p.memory=? AND p.visible=1 AND j.principal=? AND j.kind!='content_read'""",
                          (scope, memory, principal)).fetchone() is not None

    def _policy(self, scope):
        with self._db() as db:
            return db.execute("SELECT * FROM policy WHERE scope=?", (scope,)).fetchone()

    async def enabled(self, scope):
        if self.backend is None:
            return False
        row = await asyncio.to_thread(self._policy, scope.namespace)
        return scope.kind != "group" if row is None else bool(row["enabled"])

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

    async def erase(self, scope, event_id=None, memory_id=None):
        changed = await asyncio.to_thread(self._block, scope, event_id, memory_id, None)
        if changed is False:
            return "duplicate"
        self.wake.set()
        return "blocked"

    def _block(self, target, event_id, memory_id, enabled):
        scope = target.namespace
        with self._db(True) as db:
            if event_id is not None:
                db.execute("INSERT OR IGNORE INTO tombstone SELECT scope,event FROM job "
                           "WHERE scope=? AND delivery_ref=?", (scope, event_id))
            if event_id is not None and not db.execute(
                "INSERT OR IGNORE INTO tombstone VALUES (?,?)", (scope, event_id),
            ).rowcount:
                return False
            db.execute("INSERT OR IGNORE INTO policy(scope,enabled) VALUES (?,?)", (scope, target.kind != "group"))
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
        elif row["replaces"] is not None or row["kind"] in {"public_activity", "content_feedback"}:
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
        with self._db() as db:
            row = db.execute("""SELECT j.* FROM content_card c JOIN job j USING(operation)
                WHERE c.scope=? AND c.id=? AND j.state IN ('committed','failed')""",
                             (scope, card_id)).fetchone()
            card = self._card(db, row["operation"]) if row else None
            published = db.execute("SELECT memory FROM publication WHERE operation=? AND visible=1",
                                   (row["operation"],)).fetchone() if row else None
        if not card or not self._source_allowed(row["authorization_ref"], row["principal"]):
            return
        points = self.backend.scan(scope, row["operation"])
        if published and len(points) == 1:
            point = points[0]
            metadata = point.get("metadata") or {}
            if (point.get("indexed", True) and str(point["id"]) == published["memory"]
                    and metadata.get("card_id") == card_id
                    and metadata.get("card_version") == card["version"]
                    and point.get("expiration_date") == card["expires"]):
                return
        with self._db(True) as db:
            policy = db.execute("SELECT * FROM policy WHERE scope=?", (scope,)).fetchone()
            if (not policy["enabled"] or not self._card(db, row["operation"])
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

    def _read(self, query, direct_scopes, principal, purpose, tenant, bot, deadline, keywords, automatic):
        with self._db() as db:
            shared = db.execute("""SELECT scope FROM scope_grant WHERE recipient=? AND purpose=? AND tenant=? AND bot=?
                ORDER BY scope LIMIT ?""", (principal, purpose, tenant, bot, self.scope_limit)).fetchall()
        scopes = tuple(dict.fromkeys((*direct_scopes, *(row["scope"] for row in shared))))[:self.scope_limit]
        evidence = []
        counts = dict(candidates=0, low_relevance=0, unavailable=0)
        scores = []
        # A UTF-8 byte is a conservative upper bound for text tokens. Hosts also budget prompt markup.
        remaining = self.token_budget
        for scope in scopes:
            if time.monotonic() >= deadline or len(evidence) >= self.top_k:
                break
            policy = self._policy(scope)
            if not policy or not policy["enabled"]:
                continue
            search = self.backend.search_keywords if keywords else self.backend.search
            points = search(query, scope, self.top_k)
            recipient = None if scope in direct_scopes else principal
            with self._db() as db:
                if recipient is not None and not self._granted(db, scope, recipient, purpose):
                    continue
                for item in points:
                    counts["candidates"] += 1
                    score = item.get("score")
                    semantic = (item.get("score_details") or {}).get("semantic_score")
                    finite = type(semantic) in (int, float) and math.isfinite(semantic) and -1 <= semantic <= 1
                    scores.append(round(semantic, 3) if finite else None)
                    if automatic and (not finite or semantic < AUTO_RECALL_MIN_COSINE):
                        counts["low_relevance"] += 1
                        continue
                    row = db.execute("""SELECT j.event,j.kind,j.occurred,j.scope,j.scope_kind,j.principal,j.source_ref,j.authorization_ref,p.operation,p.direct,s.revision FROM publication p
                        JOIN job j USING (operation) JOIN policy s ON s.scope=p.scope
                        WHERE p.scope=? AND p.memory=? AND p.visible=1 AND s.enabled=1 AND s.revision=?""",
                        (scope, str(item["id"]), policy["revision"])).fetchone()
                    value = item.get("memory", "")
                    if (not row or not value or (row["kind"] != "content_read" and len(value.encode()) > remaining)
                            or (row["kind"] != "content_read" and any(word not in value.casefold() for word in keywords))
                            or not self._source_allowed(row["authorization_ref"], row["principal"])):
                        continue
                    card = None
                    if row["kind"] == "content_read":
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
                            value = card["summary"].encode()[:remaining].decode(errors="ignore")
                        excerpt = next((part for part in json.loads(card["excerpts"])
                                        if any(term in part.casefold() for term in query.casefold().split())), "")
                        if excerpt and len((value + "\n" + excerpt).encode()) <= remaining:
                            value += "\n" + excerpt
                        if (not value or len(value.encode()) > remaining or time.monotonic() >= deadline
                                or any(word not in value.casefold() for word in keywords)):
                            continue
                    direct = bool(row["direct"])
                    extraction_platform = None
                    if not direct and row["kind"] == "chat" and row["scope_kind"] == "private":
                        extraction_platform = _recorded_platform(row["authorization_ref"], private_only=True)
                    evidence.append(Evidence(str(item["id"]), value, row["event"], row["kind"], row["occurred"],
                                             direct, scope, row["revision"],
                                             self._speaker(row) if card is None else None, row["source_ref"],
                                             recipient, purpose if recipient else None,
                                             card["id"] if card else None, card["version"] if card else None,
                                             score if type(score) in (int, float) and math.isfinite(score) else None,
                                             semantic if finite else None,
                                             recorded_platform=_recorded_platform(row["authorization_ref"])
                                             if direct else None, extraction_platform=extraction_platform))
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

    async def recall(self, query, scopes, *, principal=None, purpose=None, require_keywords=False, automatic=False):
        if self.backend is None or self.stopping or not query or len(self.readers) >= self.recall_parallel:
            return []
        direct_scopes = tuple(dict.fromkeys(scopes))[:self.scope_limit]
        keys = tuple(scope.namespace for scope in direct_scopes)
        private_scope = next((scope for scope in direct_scopes if scope.kind == "private"
                              and scope.owner == principal), None)
        tenant = private_scope.tenant if private_scope and purpose == "private_chat" else None
        bot = private_scope.bot if tenant is not None else None
        deadline = time.monotonic() + self.recall_timeout
        query = query[:6000]
        keywords = tuple(query.casefold().split()) if require_keywords else ()
        task = asyncio.create_task(asyncio.to_thread(
            self._read, query, keys, principal, purpose, tenant, bot, deadline, keywords, automatic))
        self.readers.add(task)
        task.add_done_callback(self._finish_read)
        try:
            return await asyncio.wait_for(asyncio.shield(task), max(0, deadline - time.monotonic()))
        except Exception:
            return []

    def _finish_read(self, task):
        self.readers.discard(task)
        if not task.cancelled():
            task.exception()


    def _public_card_snapshot(self, query, parameters):
        for delay in (.05, .10, None):
            try:
                with self._db() as db:
                    return db.execute(query, parameters).fetchall()
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0)
                if delay is None or (code & 0xff) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                time.sleep(delay)

    async def recommendable_cards(self, scope, topics, *, excluded_targets=(), required_card=None):
        """Rank existing public cards locally without exporting recommendation interests."""
        if not self.ready or not self.allow_cards or scope.kind != "public" or not topics:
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
                if (target is not None or score) and self._unexpired(row["expires"]) and self._source_allowed(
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
                    if len(hits) >= self.top_k:
                        break
            return tuple(hits)

        return await asyncio.to_thread(read)

    def _public_card_evidence(self, scope, row):
        points = self.backend.scan(scope.namespace, row["operation"])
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
        if not self.ready or not self.allow_cards:
            return False

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND j.event=? AND c.url=? AND j.kind='content_read'
                  AND p.visible=1 AND s.enabled=1
            """, (scope.namespace, source_event, url))
            return any(self._unexpired(row["expires"])
                       and self._source_allowed(row["authorization_ref"], row["principal"])
                       and self._public_card_evidence(scope, row) is not None for row in rows)

        return await asyncio.to_thread(read)

    async def exact_card(self, scope, url):
        """Read the published card for this exact URL in a caller-authorized FFA scope."""
        if not self.ready or not self.allow_cards:
            return None

        def read():
            rows = self._public_card_snapshot("""
                SELECT c.*, p.memory, j.event, j.occurred, j.authorization_ref, j.principal, s.revision
                FROM content_card c JOIN publication p USING(operation,scope)
                JOIN job j USING(operation) JOIN policy s ON s.scope=c.scope
                WHERE c.scope=? AND c.url=? AND j.kind='content_read' AND p.visible=1 AND s.enabled=1
            """, (scope.namespace, url))
            for row in rows:
                if (not self._unexpired(row["expires"])
                        or not self._source_allowed(row["authorization_ref"], row["principal"])):
                    continue
                evidence = self._public_card_evidence(scope, row)
                if evidence is not None and self.evidence_active_now((evidence,)):
                    return {"title": row["title"], "url": row["url"], "summary": row["summary"],
                            "card_id": evidence.card_id, "card_version": evidence.card_version,
                            "memory_id": evidence.memory_id, "synopsis": evidence.synopsis,
                            "provenance": json.loads(row["provenance"]) if row["provenance"] else None}
            return None

        return await asyncio.to_thread(read)

    async def daily_read_cards(self, scope, start, end):
        """Read bounded, indexed public experiences within the given calendar interval."""
        if (not self.ready or not self.allow_cards or scope.kind != "public"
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
                if (self._unexpired(row["expires"]) and self._source_allowed(row["authorization_ref"], row["principal"])
                        and (hit := self._public_card_evidence(scope, row)) is not None):
                    hits.append(hit)
            return tuple(hits)

        return await asyncio.to_thread(read)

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
