"""Persistent queue primitives for bounded external read tasks."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import sqlite3
import time
from uuid import uuid4


@dataclass(frozen=True)
class Lease:
    task_id: str
    token: str
    payload: dict
    checkpoint: dict | None
    deadline: float


class TaskStore:
    """Fence every transition with a durable lease token."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_read_task (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, dedupe TEXT NOT NULL,
                    payload TEXT NOT NULL, priority INTEGER NOT NULL, created REAL NOT NULL,
                    ready REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL,
                    token TEXT, lease_until REAL, checkpoint TEXT, result TEXT,
                    UNIQUE(namespace, dedupe)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_explore_plan (
                    bot TEXT PRIMARY KEY, revision INTEGER NOT NULL, enabled INTEGER NOT NULL, config TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_explore_day (
                    bot TEXT NOT NULL, local_day TEXT NOT NULL, PRIMARY KEY(bot, local_day)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_recommendation (
                    recipient TEXT NOT NULL, target TEXT NOT NULL, token TEXT NOT NULL,
                    state TEXT NOT NULL, PRIMARY KEY(recipient, target)
                )
            """)

    def erase_recommendations(self, recipient):
        with self.transaction() as db:
            db.execute("DELETE FROM external_recommendation WHERE recipient=?", (recipient,))

    def claim_recommendation(self, recipient, target):
        token = uuid4().hex
        with self.transaction() as db:
            return token if db.execute("""
                INSERT INTO external_recommendation VALUES (?, ?, ?, 'unknown')
                ON CONFLICT(recipient,target) DO NOTHING
            """, (recipient, target, token)).rowcount else None

    def settle_recommendation(self, recipient, target, token, *, submitted):
        with self.transaction() as db:
            if submitted:
                db.execute("""
                    UPDATE external_recommendation SET state='submitted'
                    WHERE recipient=? AND target=? AND token=? AND state='unknown'
                """, (recipient, target, token))
            else:
                db.execute("""
                    DELETE FROM external_recommendation
                    WHERE recipient=? AND target=? AND token=? AND state='unknown'
                """, (recipient, target, token))

    def plan(self, bot):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT revision, enabled, config FROM external_explore_plan WHERE bot=?",
                             (bot,)).fetchone()
            latest = db.execute("""
                SELECT id, state FROM external_read_task WHERE dedupe LIKE ? AND expires>?
                ORDER BY created DESC LIMIT 1
            """, (f"explore-day:{bot}:%", self.clock())).fetchone() if row else None
        if row is None:
            return None
        return {"revision": row[0], "enabled": bool(row[1]), "config": json.loads(row[2]), "latest": latest}

    def save_plan(self, bot, config, *, authorize):
        body = json.dumps(config or {}, sort_keys=True, allow_nan=False)
        with self.transaction() as db:
            if not authorize():
                raise PermissionError("Exploration plan authorization revoked")
            return db.execute("""
                INSERT INTO external_explore_plan VALUES (?, 1, ?, ?)
                ON CONFLICT(bot) DO UPDATE SET revision=revision+1, enabled=excluded.enabled, config=excluded.config
                RETURNING revision
            """, (bot, config is not None, body)).fetchone()[0]

    def admit_exploration_day(self, bot, revision, local_day, namespace, payload, expires):
        now = self.clock()
        if expires <= now:
            return False
        body = json.dumps(payload, sort_keys=True, allow_nan=False)
        with self.transaction() as db:
            if not db.execute("""
                SELECT 1 FROM external_explore_plan WHERE bot=? AND revision=? AND enabled=1
            """, (bot, revision)).fetchone():
                return False
            if not db.execute("INSERT OR IGNORE INTO external_explore_day VALUES (?, ?)",
                              (bot, local_day)).rowcount:
                return False
            db.execute("""
                INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                    created, ready, expires, state) VALUES (?, ?, ?, ?, 3, ?, ?, ?, 'queued')
            """, (uuid4().hex, namespace, f"explore-day:{bot}:{local_day}", body, now, now, expires))
            return True

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def submit(self, namespace, dedupe, payload, *, priority, expires):
        now = self.clock()
        if not namespace or not dedupe or expires <= now or priority not in {1, 2, 3}:
            raise ValueError("Invalid task admission")
        body = json.dumps(payload, sort_keys=True, allow_nan=False)
        with self.transaction() as db:
            db.execute("""
                INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                    created, ready, expires, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                ON CONFLICT(namespace, dedupe) DO NOTHING
            """, (uuid4().hex, namespace, dedupe, body, priority, now, now, expires))
            row = db.execute("SELECT id, payload FROM external_read_task WHERE namespace=? AND dedupe=?",
                             (namespace, dedupe)).fetchone()
            if row["payload"] != body:
                raise ValueError("Task dedupe key already identifies another payload")
            return row["id"]

    def claim(self, lease_seconds):
        if lease_seconds <= 0:
            raise ValueError("Lease must have a positive lifetime")
        now = self.clock()
        with self.transaction() as db:
            db.execute("UPDATE external_read_task SET state='expired' WHERE state='queued' AND expires<=?", (now,))
            if db.execute("SELECT 1 FROM external_read_task WHERE state IN ('leased','cancelling') LIMIT 1").fetchone():
                return None
            row = db.execute("""
                SELECT * FROM external_read_task WHERE state='queued' AND ready<=?
                ORDER BY max(1, priority - cast((? - created) / 300 AS INTEGER)), created, id
                LIMIT 1
            """, (now, now)).fetchone()
            if not row:
                return None
            token = uuid4().hex
            db.execute("UPDATE external_read_task SET state='leased', token=?, lease_until=? WHERE id=?",
                       (token, min(now + lease_seconds, row["expires"]), row["id"]))
            return Lease(row["id"], token, json.loads(row["payload"]),
                         json.loads(row["checkpoint"]) if row["checkpoint"] else None,
                         min(now + lease_seconds, row["expires"]))

    def finish(self, lease, *, state, document, delay=0):
        if state not in {"queued", "succeeded", "failed"} or delay < 0:
            raise ValueError("Invalid completion")
        now = self.clock()
        body = json.dumps(document, allow_nan=False)
        with self.transaction() as db:
            if self._settle_cancelled(db, lease):
                return True
            return db.execute("""
                UPDATE external_read_task SET state=?, ready=?, token=NULL, lease_until=NULL,
                    checkpoint=CASE WHEN ?='queued' THEN ? ELSE checkpoint END,
                    result=CASE WHEN ?!='queued' THEN ? ELSE NULL END
                WHERE id=? AND token=? AND state='leased' AND lease_until>?
            """, (state, now + delay, state, body, state, body, lease.task_id, lease.token, now)).rowcount == 1

    @staticmethod
    def _settle_cancelled(db, lease):
        return db.execute("""
            UPDATE external_read_task SET state='cancelled', token=NULL, lease_until=NULL,
                checkpoint=NULL, result=NULL WHERE id=? AND token=? AND state='cancelling'
        """, (lease.task_id, lease.token)).rowcount == 1

    def recover(self, lease):
        """Call only after the supervisor has confirmed the leased execution stopped."""
        now = self.clock()
        with self.transaction() as db:
            if self._settle_cancelled(db, lease):
                return True
            return db.execute("""
                UPDATE external_read_task SET state=CASE WHEN expires<=? THEN 'expired' ELSE 'queued' END,
                    token=NULL, lease_until=NULL WHERE id=? AND token=? AND state='leased'
            """, (now, lease.task_id, lease.token)).rowcount == 1

    def cancel(self, namespace, task_id):
        """Cancel queued work and discard the result of an active lease when it settles."""
        with self.transaction() as db:
            return db.execute("""
                UPDATE external_read_task
                SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancelling' END,
                    checkpoint=NULL, result=NULL
                WHERE id=? AND namespace=? AND state IN ('queued','leased','cancelling')
            """, (task_id, namespace)).rowcount == 1

    def cancellation_requested(self, lease):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute(
                "SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='cancelling'",
                (lease.task_id, lease.token),
            ).fetchone() is not None

    def status(self, namespace, task_id):
        with self.transaction() as db:
            row = db.execute("SELECT state, result FROM external_read_task WHERE namespace=? AND id=? AND expires>?",
                             (namespace, task_id, self.clock())).fetchone()
        if row is None:
            return None
        return {"state": row["state"], "result": json.loads(row["result"]) if row["result"] else None}
