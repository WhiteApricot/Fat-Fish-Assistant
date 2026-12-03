"""Durable storage for authenticated OneBot message events awaiting the pipeline."""
from contextlib import closing, contextmanager
from enum import Enum, auto
import json
from pathlib import Path
import sqlite3
from threading import Lock

from fat_fish.core.sqlite_batch import SQLiteWriteBatch


class InboxAdmission(Enum):
    STORED = auto()
    DUPLICATE = auto()
    FULL = auto()
    OVERSIZE = auto()


class OneBotInbox:
    def __init__(self, directory, *, capacity=256, max_event_bytes=256 * 1024):
        self.path = Path(directory) / "onebot-inbox.sqlite"
        self.capacity = capacity
        self.max_event_bytes = max_event_bytes
        self._lock = Lock()
        self._writes = SQLiteWriteBatch(self._transaction)

    @contextmanager
    def _database(self):
        with self._lock, closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS inbox (
                    sequence INTEGER PRIMARY KEY,
                    instance TEXT NOT NULL, bot TEXT NOT NULL,
                    event_id TEXT NOT NULL, payload TEXT NOT NULL,
                    UNIQUE (instance, bot, event_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS mutation_started (
                    instance TEXT NOT NULL, bot TEXT NOT NULL, event_id TEXT NOT NULL,
                    PRIMARY KEY (instance, bot, event_id)
                )
            """)
            yield db

    @contextmanager
    def _transaction(self):
        with self._database() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def store(self, instance, bot, event_id, payload):
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        if len(encoded) > self.max_event_bytes:
            return InboxAdmission.OVERSIZE
        def store(db):
            if db.execute("SELECT 1 FROM inbox WHERE instance=? AND bot=? AND event_id=?",
                          (instance, bot, event_id)).fetchone():
                return InboxAdmission.DUPLICATE
            if db.execute("SELECT count(*) FROM inbox").fetchone()[0] >= self.capacity:
                return InboxAdmission.FULL
            db.execute("INSERT INTO inbox(instance,bot,event_id,payload) VALUES (?,?,?,?)",
                       (instance, bot, event_id, encoded))
            return InboxAdmission.STORED
        return self._writes.submit(store)

    def pending(self, instance, bot):
        if not self.path.exists():
            return []
        with self._database() as db:
            rows = db.execute("SELECT event_id,payload FROM inbox WHERE instance=? AND bot=? ORDER BY sequence",
                              (instance, bot)).fetchall()
        return [(event_id, json.loads(payload)) for event_id, payload in rows]

    def finish(self, instance, bot, event_id):
        def finish(db):
            db.execute("DELETE FROM mutation_started WHERE instance=? AND bot=? AND event_id=?",
                       (instance, bot, event_id))
            db.execute("DELETE FROM inbox WHERE instance=? AND bot=? AND event_id=?", (instance, bot, event_id))
        self._writes.submit(finish)

    def mark_mutation(self, instance, bot, event_id):
        def mark(db):
            affected = db.execute("""
                INSERT OR IGNORE INTO mutation_started
                SELECT instance,bot,event_id FROM inbox WHERE instance=? AND bot=? AND event_id=?
            """, (instance, bot, event_id)).rowcount
            return bool(affected) or self._has_mutation(db, instance, bot, event_id)
        if not self._writes.submit(mark):
            raise RuntimeError("Missing OneBot inbox event for management mutation")

    @staticmethod
    def _has_mutation(db, instance, bot, event_id):
        return db.execute("SELECT 1 FROM mutation_started WHERE instance=? AND bot=? AND event_id=?",
                          (instance, bot, event_id)).fetchone() is not None

    def mutation_started(self, instance, bot, event_id):
        with self._database() as db:
            return self._has_mutation(db, instance, bot, event_id)
