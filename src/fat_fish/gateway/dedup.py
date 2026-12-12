"""Bounded, persistent delivery deduplication; no message bodies stored."""
from contextlib import closing, contextmanager
import hashlib
import logging
import os
import sqlite3
from threading import Lock
import time

from fat_fish.core.sqlite_batch import SQLiteWriteBatch
from fat_fish.gateway.claim_checkpoint import ClaimCheckpoint, ClaimLedgerBusy, configure

log = logging.getLogger(__name__)

class SeenMessages:
    def __init__(self,path,clock=time.time,ttl=86400, *, durability=None):
        self.path,self.clock,self.ttl=str(path),clock,ttl
        self._schema_lock = Lock()
        self._write_lock = Lock()
        self._ready = False
        self._writer = None
        self._checkpoint = None
        self._used_checkpoint = None
        self._durability = durability or os.environ.get("FFA_CLAIM_DURABILITY", "strict")
        if self._durability not in {"strict", "balanced"}:
            raise ValueError("Invalid FFA Claim Ledger durability mode")
        self._admission_batch = SQLiteWriteBatch(self._admission_transaction)
        self._settlement_batch = SQLiteWriteBatch(self._settlement_transaction, window=0)

    def _settlement_transaction(self):
        return self._admission_transaction(settlement=True)

    def open(self):
        with self._write_lock:
            if self._writer is None:
                balanced = self._durability == "balanced"
                if balanced and sqlite3.sqlite_version_info < (3, 51, 3):
                    raise RuntimeError("Balanced Claim Ledger requires SQLite 3.51.3 or later")
                connection = sqlite3.connect(self.path, timeout=3, check_same_thread=False)
                try:
                    configure(connection, balanced=balanced)
                    self._ensure_schema(connection)
                    if balanced:
                        checkpoint = ClaimCheckpoint(self.path)
                        checkpoint.worker.start()
                        self._checkpoint = checkpoint
                except BaseException:
                    connection.close()
                    raise
                self._writer = connection

    def close(self):
        with self._write_lock:
            if self._writer is not None:
                if self._checkpoint is not None:
                    self._checkpoint.close()
                    self._checkpoint = None
                self._writer.close()
                self._writer = None

    @contextmanager
    def _admission_transaction(self, *, settlement=False):
        with self._write_lock:
            if self._writer is None:
                if self._durability == "balanced":
                    raise RuntimeError("Balanced Claim Ledger must be opened before writing")
                with self._database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
                return
            db = self._writer
            db.execute("BEGIN IMMEDIATE")
            try:
                checkpoint = self._checkpoint
                reserve = 2**20 if settlement else 0
                if checkpoint is not None and checkpoint.size() >= checkpoint.hard + reserve:
                    checkpoint.wake.set()
                    # File size alone does not show whether SQLite can recycle its frames.
                    # The worker records completion so a previously filled WAL can recover.
                    last = checkpoint.last
                    if (last is None or last is self._used_checkpoint
                            or last[0][0] or last[0][1] != last[0][2]):
                        raise ClaimLedgerBusy("Claim Ledger WAL limit reached; retry after checkpoint")
                    self._used_checkpoint = last
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            if checkpoint is not None:
                checkpoint.commits += 1
                try:
                    if checkpoint.size() >= checkpoint.soft:
                        checkpoint.wake.set()
                except OSError:
                    log.exception("Claim Ledger WAL size observation failed after commit")

    @contextmanager
    def _database(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            configure(db, balanced=self._durability == "balanced")
            self._ensure_schema(db)
            yield db

    def _ensure_schema(self, db):
        if self._ready:
            return
        with self._schema_lock:
            if not self._ready:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                db.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, expires REAL NOT NULL)")
                db.execute("""CREATE TABLE IF NOT EXISTS delivery (
                    id TEXT PRIMARY KEY, state TEXT NOT NULL, updated REAL NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS delivery_receipt (
                    id TEXT PRIMARY KEY, message_id TEXT NOT NULL
                )""")
                db.commit()
                self._ready = True

    def claim(self,scope,ident):
        if not ident:return True
        now=self.clock();key=hashlib.sha256((scope+'|'+str(ident)).encode()).hexdigest()
        def claim(db):
            db.execute('DELETE FROM seen WHERE expires <= ?',(now,))
            if db.execute('SELECT 1 FROM seen WHERE id=?',(key,)).fetchone():return False
            db.execute('INSERT INTO seen VALUES (?,?)',(key,now+self.ttl))
            db.execute('DELETE FROM seen WHERE id IN (SELECT id FROM seen ORDER BY expires DESC LIMIT -1 OFFSET 20000)')
            return True
        return self._admission_batch.submit(claim)

    @staticmethod
    def _delivery_id(scope, ident):
        return hashlib.sha256((scope + "|" + ident).encode()).hexdigest()

    def begin_delivery(self, scope, ident):
        key = self._delivery_id(scope, ident)
        def claim(db):
            return db.execute("""
                INSERT INTO delivery(id,state,updated)
                SELECT ?, 'processing', ? WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?)
                ON CONFLICT(id) DO NOTHING
                """, (key, self.clock(), key)).rowcount == 1
        return self._admission_batch.submit(claim)

    def delivery(self, scope, ident):
        started = time.monotonic()
        try:
            with self._database() as db:
                db.set_progress_handler(lambda: time.monotonic() - started > 1, 1000)
                with closing(db.execute("SELECT state FROM delivery WHERE id=?",
                                        (self._delivery_id(scope, ident),))) as cursor:
                    row = cursor.fetchone()
                return row[0] if row else None
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= .25:
                log.warning("Claim Ledger delivery reader lifetime %.3fs", elapsed)

    def delivery_receipt_time(self, scope, ident):
        with self._database() as db, closing(db.execute("""
            SELECT d.updated FROM delivery d JOIN delivery_receipt r ON r.id=d.id
            WHERE d.id=? AND d.state IN ('submitted','uncertain','unknown')
        """, (self._delivery_id(scope, ident),))) as cursor:
            row = cursor.fetchone()
            return row[0] if row else None

    def delivery_receipt_id(self, scope, ident):
        with self._database() as db, closing(db.execute("""
            SELECT r.message_id FROM delivery d JOIN delivery_receipt r ON r.id=d.id
            WHERE d.id=? AND d.state IN ('submitted','delivered')
        """, (self._delivery_id(scope, ident),))) as cursor:
            row = cursor.fetchone()
            return row[0] if row else None

    def finish_delivery(self, scope, ident, state, *, expected="processing", receipt=None):
        key = self._delivery_id(scope, ident)
        def finish(db):
            if state == "retryable":
                return db.execute("DELETE FROM delivery WHERE id=? AND state=?",
                                  (key, expected)).rowcount == 1
            changed = db.execute("UPDATE delivery SET state=?,updated=? WHERE id=? AND state=?",
                                 (state, self.clock(), key, expected)).rowcount == 1
            if changed and receipt is not None:
                db.execute("INSERT OR REPLACE INTO delivery_receipt VALUES (?, ?)", (key, receipt))
            return changed
        return self._settlement_batch.submit(finish)
