"""Local authoritative FFA task requests and projected Worker events."""
from contextlib import closing, contextmanager
import json
import sqlite3
import time
from uuid import uuid4

from .protocol import STATES, TERMINAL


class WorkStore:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY, source TEXT NOT NULL UNIQUE,
                    principal TEXT NOT NULL, account TEXT NOT NULL, conversation TEXT NOT NULL,
                    role TEXT NOT NULL, worker_id TEXT NOT NULL, action TEXT NOT NULL,
                    params TEXT NOT NULL, origin TEXT NOT NULL, created REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending_submit', seq INTEGER NOT NULL DEFAULT 0,
                    result TEXT, code TEXT, grant_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events(
                    task_id TEXT NOT NULL, seq INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
                    PRIMARY KEY(task_id, seq), FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS artifacts(
                    task_id TEXT NOT NULL, artifact_id TEXT NOT NULL, detail TEXT NOT NULL,
                    PRIMARY KEY(task_id, artifact_id), FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS artifact_retention(
                    task_id TEXT NOT NULL, artifact_id TEXT NOT NULL, stored_at REAL NOT NULL,
                    expired INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(task_id, artifact_id),
                    FOREIGN KEY(task_id, artifact_id) REFERENCES artifacts(task_id, artifact_id)
                );
                CREATE TABLE IF NOT EXISTS task_finished(
                    task_id TEXT PRIMARY KEY, finished_at REAL NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE TABLE IF NOT EXISTS delivery_pending(
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), revision TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, issue TEXT
                );
                CREATE INDEX IF NOT EXISTS delivery_due ON delivery_pending(due);
                CREATE INDEX IF NOT EXISTS worker_tasks ON tasks(worker_id,state);
                CREATE TABLE IF NOT EXISTS agent_persona_parts(
                    task_id TEXT NOT NULL, seq INTEGER NOT NULL, parts TEXT NOT NULL,
                    PRIMARY KEY(task_id, seq), FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
            """)
            db.execute("""
                INSERT OR IGNORE INTO artifact_retention(task_id, artifact_id, stored_at)
                SELECT task_id, artifact_id, ? FROM artifacts
            """, (time.time(),))
            db.execute("""
                INSERT OR IGNORE INTO task_finished(task_id, finished_at)
                SELECT id, ? FROM tasks
                WHERE state IN ('succeeded','failed','cancelled','expired','interrupted','rejected')
            """, (time.time(),))

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def create(self, source, requester, worker_id, action, params, origin):
        with self._transaction() as db:
            written = db.execute("""
                INSERT INTO tasks(id, source,principal,account,conversation,role,worker_id,action,params,origin,created,grant_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source) DO NOTHING
            """, (str(uuid4()), source, requester.principal, requester.account, requester.conversation,
                  requester.role, worker_id, action, json.dumps(params), json.dumps(origin), time.time(), str(uuid4())))
            row = db.execute("SELECT * FROM tasks WHERE source=?", (source,)).fetchone()
            return dict(row), written.rowcount == 1

    def get(self, task_id):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def get_by_source(self, source):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE source=?", (source,)).fetchone()
            return dict(row) if row else None

    def session_history(self, requester):
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM tasks WHERE principal=? AND account=? AND conversation=? AND role=?
                    AND action='agent.run' ORDER BY created DESC, id DESC
            """, (requester.principal, requester.account, requester.conversation, requester.role))]

    def list_for(self, requester, *, action=None, prefix=None):
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM tasks WHERE principal=? AND account=? AND conversation=? AND role=?
                    AND (? IS NULL OR action=?)
                    AND (? IS NULL OR instr(replace(id, '-', ''), ?)=1)
                ORDER BY created DESC LIMIT 20
            """, (requester.principal, requester.account, requester.conversation, requester.role, action, action,
                  prefix, prefix))]

    def persona_parts(self, task_id, seq, parts=None):
        with self._transaction() as db:
            if parts is not None:
                db.execute("INSERT OR IGNORE INTO agent_persona_parts VALUES(?,?,?)", (task_id, seq, json.dumps(parts)))
            row = db.execute("SELECT parts FROM agent_persona_parts WHERE task_id=? AND seq=?", (task_id, seq)).fetchone()
            return json.loads(row["parts"]) if row else None

    @staticmethod
    def _enqueue(db, task_id):
        # Only the current projection is deliverable. Individual parts use the platform operation ledger.
        db.execute("""INSERT OR REPLACE INTO delivery_pending(task_id, revision, due)
                      VALUES (?,?,?)""", (task_id, str(uuid4()), time.time()))

    def pending_delivery(self, task_id):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM delivery_pending WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def due_deliveries(self):
        with self._transaction() as db:
            return [row[0] for row in db.execute("""
                SELECT task_id FROM delivery_pending WHERE issue IS NULL AND due<=? ORDER BY due LIMIT 64
            """, (time.time(),))]

    def settle_delivery(self, item, issue=None):
        with self._transaction() as db:
            key = item["task_id"], item["revision"]
            if issue is None:
                db.execute("DELETE FROM delivery_pending WHERE task_id=? AND revision=?", key)
                return
            attempts = item["attempts"] + 1
            if issue == "retry":
                issue = None if attempts < 5 else "failed"
            db.execute("""UPDATE delivery_pending SET attempts=?, due=?, issue=?
                          WHERE task_id=? AND revision=?""",
                       (attempts, time.time() + 2 ** attempts, issue, *key))

    def restore_position(self, row):
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute("SELECT state,detail FROM events WHERE task_id=? AND seq=?",
                               (row["id"], row["seq"])).fetchone()
            if not event:
                return
            changed = db.execute("""UPDATE tasks SET state=?, code=? WHERE id=? AND seq=?
                AND state='outcome_unknown' AND code='outcome_unknown'""",
                (event["state"], json.loads(event["detail"]).get("code"), row["id"], row["seq"]))
            if changed.rowcount:
                db.execute("DELETE FROM delivery_pending WHERE task_id=?", (row["id"],))
                if event["state"] in {"waiting_approval", "waiting_input"}:
                    self._enqueue(db, row["id"])

    def unresolved(self, row):
        with self._transaction() as db:
            changed = db.execute("""UPDATE tasks SET state='outcome_unknown',code='outcome_unknown'
                WHERE id=? AND worker_id=? AND seq=? AND state=? AND state!='outcome_unknown'""",
                (row["id"], row["worker_id"], row["seq"], row["state"]))
            if changed.rowcount:
                self._enqueue(db, row["id"])
            return bool(changed.rowcount)

    def _pages(self, sql, params, size):
        # Task rows are append-only. Bound this pass without holding a read transaction over I/O.
        with self._transaction() as db:
            upper = db.execute("SELECT coalesce(max(rowid),0) FROM tasks").fetchone()[0]
        cursor = 0
        while cursor < upper:
            with self._transaction() as db:
                rows = db.execute(sql + " AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
                                  (*params, cursor, upper, size)).fetchall()
            if not rows:
                return
            cursor = rows[-1]["rowid"]
            yield [dict(row) for row in rows]

    def active_for(self, worker_id, *, include_unknown=True, pages=False):
        batches = self._pages("""
                SELECT rowid,* FROM tasks WHERE worker_id=? AND state IN
                ('pending_submit','submitted','queued','running','waiting_input','waiting_approval',
                 'paused','cancelling','outcome_unknown')
                AND (? OR state!='outcome_unknown')
            """, (worker_id, include_unknown), 64)
        return batches if pages else [row for page in batches for row in page]

    def waiting_for(self, requester):
        with self._transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM tasks WHERE principal=? AND account=? AND conversation=? AND role=?
                    AND state IN ('waiting_input','waiting_approval')
                ORDER BY created DESC LIMIT 64
            """, (requester.principal, requester.account, requester.conversation, requester.role))]

    def recent_requests(self, requester):
        with self._transaction() as db:
            return db.execute("""
                SELECT events.task_id, json_extract(events.detail,'$.result.request_id')
                FROM events JOIN tasks ON tasks.id=events.task_id
                WHERE tasks.principal=? AND tasks.account=? AND tasks.conversation=? AND tasks.role=?
                    AND events.state IN ('waiting_input','waiting_approval')
                    AND json_type(events.detail,'$.result.request_id')='text'
                ORDER BY tasks.created DESC, events.seq DESC LIMIT 32
            """, (requester.principal, requester.account, requester.conversation, requester.role)).fetchall()

    def missing_artifacts(self, worker_id, *, pages=False):
        batches = self._pages("""
                SELECT rowid,* FROM tasks WHERE worker_id=? AND (
                    state='succeeded' OR (
                        state='failed' AND action IN ('script.run','project.lookup') AND code='script_failed'
                        AND json_type(result,'$.returncode')='integer'
                        AND json_extract(result,'$.returncode')!=0
                    )
                )
                AND EXISTS (
                    SELECT 1 FROM json_each(json_array(
                        json_extract(tasks.result,'$.artifact.artifact_id'),
                        CASE WHEN tasks.action='agent.run' AND tasks.state='succeeded'
                             THEN json_extract(tasks.result,'$.public_report.artifact_id') END
                    )) expected
                    WHERE expected.type='text' AND NOT EXISTS (
                        SELECT 1 FROM artifacts WHERE task_id=tasks.id AND artifact_id=expected.value
                    )
                )
            """, (worker_id,), 32)
        return batches if pages else [row for page in batches for row in page]

    def receipt(self, task_id, worker_id, accepted, code=None):
        with self._transaction() as db:
            changed = db.execute("""
                UPDATE tasks SET state=?,code=? WHERE id=? AND worker_id=? AND (state='pending_submit' OR (state='outcome_unknown' AND seq=0 AND code='outcome_unknown'))
            """, ("submitted" if accepted else "rejected", code, task_id, worker_id))
            if accepted and changed.rowcount:
                db.execute("DELETE FROM delivery_pending WHERE task_id=?", (task_id,))
            if not accepted and changed.rowcount:
                self._enqueue(db, task_id)
                db.execute("INSERT INTO task_finished VALUES(?,?)", (task_id, time.time()))

    def event(self, task_id, worker_id, seq, state, detail, *, snapshot=False):
        if type(seq) is not int or not 0 < seq <= (2 ** 53 - 1) or state not in STATES:
            raise ValueError("Invalid Work event")
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,seq FROM tasks WHERE id=? AND worker_id=?", (task_id, worker_id)).fetchone()
            if not row:
                raise ValueError("Unknown task")
            if seq <= row["seq"] or row["state"] in TERMINAL | {"rejected"}:
                return row["seq"], False
            if not snapshot and seq != row["seq"] + 1:
                return row["seq"], False
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (task_id, seq, state, json.dumps(detail)))
            db.execute("UPDATE tasks SET seq=?,state=?,result=?,code=? WHERE id=?",
                       (seq, state, json.dumps(detail.get("result")), detail.get("code"), task_id))
            result = detail.get("result")
            popup = (state == "running" and isinstance(result, dict) and
                     result.get("effect") == "popup" and result.get("disposition") == "started")
            if state in TERMINAL | {"waiting_input", "waiting_approval", "outcome_unknown"} or popup:
                self._enqueue(db, task_id)
            else:
                db.execute("DELETE FROM delivery_pending WHERE task_id=?", (task_id,))
            if state in TERMINAL:
                db.execute("INSERT INTO task_finished VALUES(?,?)", (task_id, time.time()))
            return seq, True

    def popup_started(self, task_id):
        with self._transaction() as db:
            return db.execute("""
                SELECT 1 FROM events WHERE task_id=? AND state='running'
                    AND json_extract(detail,'$.result.effect')='popup'
                    AND json_extract(detail,'$.result.disposition')='started' LIMIT 1
            """, (task_id,)).fetchone() is not None

    def put_artifact(self, task_id, artifact_id, detail):
        with self._transaction() as db:
            inserted = db.execute("""
                INSERT INTO artifacts VALUES(?,?,?) ON CONFLICT(task_id,artifact_id) DO NOTHING
            """, (task_id, artifact_id, json.dumps(detail)))
            db.execute("""
                INSERT OR IGNORE INTO artifact_retention(task_id, artifact_id, stored_at) VALUES(?,?,?)
            """, (task_id, artifact_id, time.time()))

            if inserted.rowcount and db.execute(
                    "SELECT 1 FROM task_finished WHERE task_id=?", (task_id,)).fetchone():
                self._enqueue(db, task_id)

    def artifact(self, task_id, artifact_id, *, include_expired=False, valid_after=None):
        with self._transaction() as db:
            row = db.execute("""
                SELECT detail, expired, stored_at, finished_at
                FROM artifacts JOIN artifact_retention USING(task_id, artifact_id)
                LEFT JOIN task_finished USING(task_id)
                WHERE task_id=? AND artifact_id=?
            """, (task_id, artifact_id)).fetchone()
            if row is None:
                return None
            expired = row["expired"] or (valid_after is not None and row["finished_at"] is not None
                                        and max(row["stored_at"], row["finished_at"]) <= valid_after)
            if expired and not include_expired:
                return None
            result = json.loads(row["detail"])
            if expired:
                result["expired"] = True
            return result

    def overwrite_upload(self, task_id):
        with self._transaction() as db:
            row = db.execute("""
                SELECT detail FROM artifacts JOIN artifact_retention USING(task_id, artifact_id)
                JOIN tasks ON tasks.id=task_id WHERE task_id=? AND expired=0 AND tasks.action='file.stat'
            """, (task_id,)).fetchone()
            return json.loads(row["detail"]) if row is not None else None

    def artifacts_due(self, cutoff):
        with self._transaction() as db:
            return [(row["task_id"], row["artifact_id"], json.loads(row["detail"])) for row in db.execute("""
                SELECT task_id, artifact_id, detail FROM artifact_retention
                JOIN artifacts USING(task_id, artifact_id) JOIN task_finished USING(task_id)
                WHERE expired=0 AND stored_at<=? AND finished_at<=?
                AND NOT EXISTS (SELECT 1 FROM delivery_pending d
                                WHERE d.task_id=task_finished.task_id AND d.issue IS NULL)
                ORDER BY stored_at LIMIT 256
            """, (cutoff, cutoff))]

    def mark_artifact_expired(self, task_id, artifact_id):
        with self._transaction() as db:
            db.execute("UPDATE artifact_retention SET expired=1 WHERE task_id=? AND artifact_id=?",
                       (task_id, artifact_id))
