"""SQLite state for the instance-wide Bilibili interaction switch."""
from contextlib import closing
import sqlite3

from fat_fish.external_platform.policy import InteractionPolicy


class InteractionSettings:
    def __init__(self, path):
        self.path = path

    def apply(self, actor, enabled=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS interaction_policy (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
                    revision INTEGER NOT NULL
                )
            """)
            row = db.execute("SELECT enabled, revision FROM interaction_policy WHERE id=1").fetchone()
            current = InteractionPolicy(bool(row[0]), row[1]) if row else InteractionPolicy()
            if enabled is None:
                return current
            changed = current.change(actor, enabled)
            if current != changed:
                db.execute("""
                    INSERT INTO interaction_policy VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, revision=excluded.revision
                """, (changed.enabled, changed.revision))
            return changed
