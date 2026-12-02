"""Durable storage for authenticated OneBot message events awaiting the pipeline."""
from contextlib import closing, contextmanager
from enum import Enum, auto
import json
from pathlib import Path
import sqlite3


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

    @contextmanager
    def _database(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS inbox (
                    sequence INTEGER PRIMARY KEY,
                    instance TEXT NOT NULL, bot TEXT NOT NULL,
                    event_id TEXT NOT NULL, payload TEXT NOT NULL,
                    UNIQUE (instance, bot, event_id)
                )
            """)
            yield db

    def store(self, instance, bot, event_id, payload):
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        if len(encoded) > self.max_event_bytes:
            return InboxAdmission.OVERSIZE
        with self._database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM inbox WHERE instance=? AND bot=? AND event_id=?",
                          (instance, bot, event_id)).fetchone():
                return InboxAdmission.DUPLICATE
            if db.execute("SELECT count(*) FROM inbox").fetchone()[0] >= self.capacity:
                return InboxAdmission.FULL
            db.execute("INSERT INTO inbox(instance,bot,event_id,payload) VALUES (?,?,?,?)",
                       (instance, bot, event_id, encoded))
            return InboxAdmission.STORED

    def pending(self, instance, bot):
        if not self.path.exists():
            return []
        with self._database() as db:
            rows = db.execute("SELECT event_id,payload FROM inbox WHERE instance=? AND bot=? ORDER BY sequence",
                              (instance, bot)).fetchall()
        return [(event_id, json.loads(payload)) for event_id, payload in rows]

    def finish(self, instance, bot, event_id):
        with self._database() as db:
            db.execute("DELETE FROM inbox WHERE instance=? AND bot=? AND event_id=?", (instance, bot, event_id))
