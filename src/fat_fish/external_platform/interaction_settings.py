"""SQLite state for the instance-wide Bilibili interaction switch."""
from contextlib import closing
import json
import sqlite3

from fat_fish.external_platform.policy import InteractionPolicy


class InteractionSettings:
    def __init__(self, path):
        self.path = path

    def apply(self, actor, enabled=None, *, source=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS interaction_policy (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
                    revision INTEGER NOT NULL
                )
            """)
            if "scope" not in {column[1] for column in db.execute("PRAGMA table_info(interaction_policy)")}:
                db.execute("ALTER TABLE interaction_policy ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
            row = db.execute("SELECT enabled, revision, scope FROM interaction_policy WHERE id=1").fetchone()
            current = InteractionPolicy(bool(row[0]), row[1], row[2]) if row else InteractionPolicy()
            if enabled is None:
                return current
            changed = current.change(actor, enabled)
            if current != changed:
                db.execute("""
                    INSERT INTO interaction_policy (id, enabled, revision, scope) VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, revision=excluded.revision,
                        scope=excluded.scope
                """, (changed.enabled, changed.revision, changed.scope))
            if source is not None:
                db.execute("CREATE TABLE IF NOT EXISTS interaction_source (id INTEGER PRIMARY KEY, revision INTEGER, payload TEXT)")
                db.execute("INSERT OR IGNORE INTO interaction_source VALUES (1, ?, ?)",
                           (changed.revision, json.dumps(source, ensure_ascii=False)))
                db.execute("UPDATE interaction_source SET revision=?, payload=? WHERE id=1 AND revision!=?",
                           (changed.revision, json.dumps(source, ensure_ascii=False), changed.revision))
            return changed

    def replies(self, *, limit=None, authors=(), authorize=None):
        import re

        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_replies (
                id INTEGER PRIMARY KEY CHECK(id=1), quota INTEGER NOT NULL, authors TEXT NOT NULL
            )""")
            if limit is None:
                row = db.execute("SELECT quota,authors FROM interaction_replies WHERE id=1").fetchone()
                return {"quota": row[0], "authors": json.loads(row[1])} if row else {"quota": 2, "authors": []}
            if (type(limit) is not int or not 0 <= limit <= 20 or len(authors) > 30
                    or len(set(authors)) != len(authors)
                    or any(not re.fullmatch(r"[1-9][0-9]{0,23}", uid) for uid in authors)):
                raise ValueError("Invalid autonomous reply settings")
            db.execute("BEGIN IMMEDIATE")
            if authorize is None or not authorize():
                raise PermissionError("Owner authorization changed")
            db.execute("""INSERT INTO interaction_replies VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET quota=excluded.quota,authors=excluded.authors""",
                (limit, json.dumps(list(authors))))
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_policy'").fetchone():
                db.execute("UPDATE interaction_policy SET revision=revision+1 WHERE id=1")
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_source'").fetchone():
                    db.execute("""UPDATE interaction_source SET revision=revision+1
                                  WHERE revision=(SELECT revision-1 FROM interaction_policy WHERE id=1)""")
            return {"quota": limit, "authors": list(authors)}

    def source(self, revision):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_source'").fetchone():
                return None
            row = db.execute("SELECT payload FROM interaction_source WHERE id=1 AND revision=?", (revision,)).fetchone()
            return json.loads(row[0]) if row else None
