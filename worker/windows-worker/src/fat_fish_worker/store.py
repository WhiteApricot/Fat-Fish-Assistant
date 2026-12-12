"""Durable worker-side task records and replayable result events."""

import json
import sqlite3


TERMINAL = {"succeeded", "failed", "cancelled", "expired", "interrupted", "outcome_unknown"}


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS task(
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL, seq INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event(
                task_id TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(task_id,seq)
            );
            CREATE TABLE IF NOT EXISTS native_session(
                task_id TEXT PRIMARY KEY, engine TEXT, session_id TEXT NOT NULL, can_continue INTEGER NOT NULL
            );""")
        native_columns = {column[1] for column in self.db.execute("PRAGMA table_info(native_session)")}
        for name in ("workspace_id", "model", "effort"):
            if name not in native_columns:
                self.db.execute(f"ALTER TABLE native_session ADD COLUMN {name} TEXT")
        for task, state in self.db.execute("SELECT id,state FROM task").fetchall():
            if state not in TERMINAL:
                self.event(task, "outcome_unknown", code="restarted_before_settlement")

    def close(self):
        self.db.close()

    def admit(self, task, digest):
        row = self.db.execute("SELECT digest FROM task WHERE id=?", (task,)).fetchone()
        if row:
            return "duplicate" if row[0] == digest else "conflict"
        with self.db:
            self.db.execute("INSERT INTO task VALUES (?,?,'queued',0)", (task, digest))
        return "accepted"

    def event(self, task, state, **fields):
        with self.db:
            cursor = self.db.execute(
                "UPDATE task SET state=?, seq=seq+1 WHERE id=? RETURNING seq", (state, task)
            )
            seq = cursor.fetchone()[0]
            result = dict(task_id=task, state=state, seq=seq, **fields)
            self.db.execute("INSERT INTO event VALUES (?,?,?)", (task, seq, json.dumps(result, ensure_ascii=False)))
        return result

    def position(self, task):
        return self.db.execute("SELECT state,seq FROM task WHERE id=?", (task,)).fetchone()

    def events(self, task, after):
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT data FROM event WHERE task_id=? AND seq>? ORDER BY seq", (task, after)
        )]

    def recent(self, limit=20):
        return [{"task_id": task, "state": state} for task, state in self.db.execute(
            "SELECT id,state FROM task ORDER BY rowid DESC LIMIT ?", (limit,)
        )]

    def native(self, task, engine, session, can_continue, *, workspace_id=None, model=None, effort=None):
        with self.db:
            self.db.execute("""
                INSERT INTO native_session(task_id, engine, session_id, can_continue, workspace_id, model, effort)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET engine=excluded.engine, session_id=excluded.session_id,
                    can_continue=excluded.can_continue,
                    workspace_id=coalesce(excluded.workspace_id, native_session.workspace_id),
                    model=coalesce(excluded.model, native_session.model), effort=coalesce(excluded.effort, native_session.effort)
            """, (task, engine, session, can_continue, workspace_id, model, effort))

    def native_session(self, task):
        row = self.db.execute("""
            SELECT n.engine,n.session_id,n.can_continue,n.workspace_id,n.model,n.effort,t.state
            FROM native_session n JOIN task t ON t.id = n.task_id WHERE n.task_id = ?
        """, (task,)).fetchone()
        if row:
            return dict(zip(("engine", "session_id", "can_continue", "workspace_id", "model", "effort", "state"), row))
