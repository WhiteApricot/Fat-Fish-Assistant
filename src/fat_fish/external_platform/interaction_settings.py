"""SQLite state for the instance-wide Bilibili interaction switch."""
from contextlib import closing
import json
import sqlite3

from fat_fish.external_platform.policy import InteractionPolicy


def valid_reply_quota(count):
    # Keep the value exact when exchanging settings with the desktop UI.
    return type(count) is int and 0 <= count <= (1 << 53) - 1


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

    def replies(self, *, stranger_limit=None, assistant_user_limit=None, authors=(), authorize=None, limit=None):
        import re

        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_replies (
                id INTEGER PRIMARY KEY CHECK(id=1), quota INTEGER NOT NULL, authors TEXT NOT NULL,
                assistant_user_quota INTEGER NOT NULL DEFAULT 100
            )""")
            if "assistant_user_quota" not in {column[1] for column in db.execute("PRAGMA table_info(interaction_replies)")}:
                db.execute("ALTER TABLE interaction_replies ADD COLUMN assistant_user_quota INTEGER NOT NULL DEFAULT 100")
            row = db.execute("SELECT quota,authors,assistant_user_quota FROM interaction_replies WHERE id=1").fetchone()
            if limit is not None and stranger_limit is not None:
                raise ValueError("Duplicate stranger reply limit")
            if stranger_limit is None:
                stranger_limit = limit
            if stranger_limit is None and assistant_user_limit is None:
                stranger, known, configured_authors = (row[0], row[2], json.loads(row[1])) if row else (3, 100, [])
                return {"quota": stranger, "stranger_replies_per_7d": stranger,
                        "assistant_user_replies_per_7d": known, "authors": configured_authors}
            stranger = stranger_limit if stranger_limit is not None else row[0] if row else 3
            known = assistant_user_limit if assistant_user_limit is not None else row[2] if row else 100
            if (not all(valid_reply_quota(count) for count in (stranger, known))
                    or len(authors) > 30
                    or len(set(authors)) != len(authors)
                    or any(not re.fullmatch(r"[1-9][0-9]{0,23}", uid) for uid in authors)):
                raise ValueError("Invalid autonomous reply settings")
            if authorize is None or not authorize():
                raise PermissionError("Owner authorization changed")
            db.execute("""INSERT INTO interaction_replies (id,quota,authors,assistant_user_quota) VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET quota=excluded.quota,authors=excluded.authors,
                    assistant_user_quota=excluded.assistant_user_quota""",
                (stranger, json.dumps(list(authors)), known))
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_policy'").fetchone():
                db.execute("UPDATE interaction_policy SET revision=revision+1 WHERE id=1")
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_source'").fetchone():
                    db.execute("""UPDATE interaction_source SET revision=revision+1
                                  WHERE revision=(SELECT revision-1 FROM interaction_policy WHERE id=1)""")
            return {"quota": stranger, "stranger_replies_per_7d": stranger,
                    "assistant_user_replies_per_7d": known, "authors": list(authors)}

    def source(self, revision):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='interaction_source'").fetchone():
                return None
            row = db.execute("SELECT payload FROM interaction_source WHERE id=1 AND revision=?", (revision,)).fetchone()
            return json.loads(row[0]) if row else None
