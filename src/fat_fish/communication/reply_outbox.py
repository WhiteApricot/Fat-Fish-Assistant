"""Crash recovery for native OneBot replies, independent of Claim WAL pressure."""
from contextlib import closing, contextmanager
import logging
from pathlib import Path
import sqlite3
from threading import Lock


logger = logging.getLogger(__name__)


class ReplyOutbox:
    def __init__(self, ledger_path, capacity=256):
        self.path = Path(ledger_path).with_name(Path(ledger_path).name + ".reply-outbox")
        self.capacity = capacity
        self._lock = Lock()

    @contextmanager
    def _database(self):
        with self._lock, closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS pending_reply (
                    scope TEXT NOT NULL, operation TEXT NOT NULL,
                    state TEXT NOT NULL, receipt TEXT,
                    PRIMARY KEY (scope, operation)
                )
            """)
            yield db

    def reserve(self, scope, operation):
        with self._database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM pending_reply WHERE scope=? AND operation=?",
                          (scope, operation)).fetchone():
                return False
            if db.execute("SELECT count(*) FROM pending_reply").fetchone()[0] >= self.capacity:
                logger.warning("OneBot reply outbox is full (capacity=%d)", self.capacity)
                return False
            db.execute("INSERT INTO pending_reply VALUES (?, ?, 'uncertain', NULL)", (scope, operation))
            return True

    def record(self, scope, operation, state, receipt):
        with self._database() as db:
            if db.execute("UPDATE pending_reply SET state=?, receipt=? WHERE scope=? AND operation=?",
                          (state, receipt, scope, operation)).rowcount != 1:
                raise RuntimeError("Missing OneBot reply outbox reservation")

    def pending(self):
        if not self.path.exists():
            return []
        with self._database() as db:
            return db.execute("SELECT scope, operation, state, receipt FROM pending_reply").fetchall()

    def contains(self, scope, operation):
        if not self.path.exists():
            return False
        with self._database() as db:
            return db.execute("SELECT 1 FROM pending_reply WHERE scope=? AND operation=?",
                              (scope, operation)).fetchone() is not None

    def remove(self, scope, operation):
        with self._database() as db:
            db.execute("DELETE FROM pending_reply WHERE scope=? AND operation=?", (scope, operation))
