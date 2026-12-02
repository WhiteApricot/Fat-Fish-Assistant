"""Bounded, persistent delivery deduplication; no message bodies stored."""
from contextlib import closing, contextmanager
import hashlib
import sqlite3
from threading import Lock
import time

from fat_fish.core.sqlite_batch import SQLiteWriteBatch

class SeenMessages:
    def __init__(self,path,clock=time.time,ttl=86400):
        self.path,self.clock,self.ttl=str(path),clock,ttl
        self._schema_lock = Lock()
        self._write_lock = Lock()
        self._ready = False
        self._writer = None
        self._admission_batch = SQLiteWriteBatch(self._admission_transaction)

    def open(self):
        with self._write_lock:
            if self._writer is None:
                connection = sqlite3.connect(self.path, timeout=3, check_same_thread=False)
                try:
                    self._ensure_schema(connection)
                except BaseException:
                    connection.close()
                    raise
                self._writer = connection

    def close(self):
        with self._write_lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None

    @contextmanager
    def _admission_transaction(self):
        with self._write_lock:
            if self._writer is None:
                with self._database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
                return
            db = self._writer
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextmanager
    def _database(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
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
        with self._database() as db:
            row = db.execute("SELECT state FROM delivery WHERE id=?",
                             (self._delivery_id(scope, ident),)).fetchone()
            return row[0] if row else None

    def finish_delivery(self, scope, ident, state, *, expected="processing"):
        key = self._delivery_id(scope, ident)
        def finish(db):
            if state == "retryable":
                return db.execute("DELETE FROM delivery WHERE id=? AND state=?",
                                  (key, expected)).rowcount == 1
            return db.execute("UPDATE delivery SET state=?,updated=? WHERE id=? AND state=?",
                              (state, self.clock(), key, expected)).rowcount == 1
        return self._admission_batch.submit(finish)
