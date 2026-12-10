"""Durable staging for authorized, independently verified Bilibili DM pages."""

from contextlib import closing, contextmanager
import sqlite3

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId, identifier


class BiliInbox:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS bili_dm_cursor (
                    instance TEXT NOT NULL, bot TEXT NOT NULL, peer TEXT NOT NULL,
                    cursor TEXT NOT NULL, PRIMARY KEY(instance, bot, peer)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS bili_dm_grant (
                    instance TEXT NOT NULL, bot TEXT NOT NULL, peer TEXT NOT NULL,
                    revision INTEGER NOT NULL, PRIMARY KEY(instance, bot, peer)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS bili_dm_event (
                    instance TEXT NOT NULL, bot TEXT NOT NULL, peer TEXT NOT NULL,
                    id TEXT NOT NULL, occurred REAL NOT NULL, text TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(instance, bot, peer, id)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS bili_dm_withdrawn (
                    instance TEXT NOT NULL, bot TEXT NOT NULL, peer TEXT NOT NULL, id TEXT NOT NULL,
                    PRIMARY KEY(instance, bot, peer, id)
                )
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _conversation(instance, bot, peer):
        if bot == peer or any(not isinstance(uid, str) or not uid.isascii() or not uid.isdecimal()
                              for uid in (bot, peer)):
            raise ValueError("Invalid Bilibili DM parties")
        return Conversation(ProviderId("bilibili", instance), bot, ChatKind.PRIVATE, peer, "dm")

    def bind_grant(self, *, instance, bot, peer, revision):
        """A changed grant must never deliver text staged under its predecessor."""
        self._conversation(instance, bot, peer)
        if type(revision) is not int or revision <= 0:
            raise ValueError("Invalid DM grant revision")
        scope = (instance, bot, peer)
        with self.transaction() as db:
            prior = db.execute("""
                SELECT revision FROM bili_dm_grant WHERE instance=? AND bot=? AND peer=?
            """, scope).fetchone()
            if prior is not None and prior[0] >= revision:
                return prior[0] == revision
            db.execute("""
                INSERT INTO bili_dm_grant VALUES (?, ?, ?, ?)
                ON CONFLICT(instance,bot,peer) DO UPDATE SET revision=excluded.revision
            """, (*scope, revision))
            db.execute("DELETE FROM bili_dm_cursor WHERE instance=? AND bot=? AND peer=?", scope)
            db.execute("""
                UPDATE bili_dm_event SET delivered=1, text=''
                WHERE instance=? AND bot=? AND peer=? AND delivered=0
            """, scope)
            return True

    def cursor(self, instance, bot, peer):
        with self.transaction() as db:
            row = db.execute("SELECT cursor FROM bili_dm_cursor WHERE instance=? AND bot=? AND peer=?",
                             (instance, bot, peer)).fetchone()
            return row[0] if row else None

    def stage(self, *, instance, bot, peer, expected_cursor, next_cursor, rows, withdrawn=(), grant_revision=None):
        """Caller must verify the fetched account, recipient and current DM admission."""
        room = self._conversation(instance, bot, peer)
        if not isinstance(next_cursor, str) or not 0 < len(next_cursor) <= 4096 or len(rows) > 300 or len(withdrawn) > 300:
            raise ValueError("Invalid DM page")
        for ident in withdrawn:
            identifier(ident)
        messages = []
        for row in rows:
            if row["sender"] != peer or row["type"] != 1:
                raise ValueError("Unexpected sender or message type in normalized inbox page")
            if not isinstance(row["text"], str) or not 0 < len(row["text"]) <= 4000:
                raise ValueError("Invalid DM body")
            messages.append(MessageEvent(room, Account(room.provider, peer), row["key"],
                                         row["ts"], row["text"]))
        with self.transaction() as db:
            scope = (instance, bot, peer)
            if grant_revision is not None:
                grant = db.execute("""
                    SELECT revision FROM bili_dm_grant WHERE instance=? AND bot=? AND peer=?
                """, scope).fetchone()
                if grant is None or grant[0] != grant_revision:
                    return False
            current = db.execute("SELECT cursor FROM bili_dm_cursor WHERE instance=? AND bot=? AND peer=?",
                                 scope).fetchone()
            if (current[0] if current else None) != expected_cursor:
                return False
            for ident in withdrawn:
                db.execute("INSERT OR IGNORE INTO bili_dm_withdrawn VALUES (?, ?, ?, ?)", (*scope, ident))
                db.execute("""
                    UPDATE bili_dm_event SET delivered=1, text=''
                    WHERE instance=? AND bot=? AND peer=? AND id=?
                """, (*scope, ident))
            for event in messages:
                ident = (*scope, event.message_id)
                if db.execute("SELECT 1 FROM bili_dm_withdrawn WHERE instance=? AND bot=? AND peer=? AND id=?",
                              ident).fetchone():
                    continue
                old = db.execute("""
                    SELECT occurred, text, delivered FROM bili_dm_event WHERE instance=? AND bot=? AND peer=? AND id=?
                """, ident).fetchone()
                if old is None:
                    db.execute("INSERT INTO bili_dm_event VALUES (?, ?, ?, ?, ?, ?, 0)",
                               (*ident, event.timestamp, event.text))
                elif old[0] != event.timestamp or (not old[2] and old[1] != event.text):
                    raise ValueError("DM event key reused with a different payload")
            db.execute("""
                INSERT INTO bili_dm_cursor VALUES (?, ?, ?, ?)
                ON CONFLICT(instance, bot, peer) DO UPDATE SET cursor=excluded.cursor
            """, (*scope, next_cursor))
        return True

    def pending(self, instance, bot, peer):
        room = self._conversation(instance, bot, peer)
        with self.transaction() as db:
            rows = db.execute("""
                SELECT id, occurred, text FROM bili_dm_event
                WHERE instance=? AND bot=? AND peer=? AND delivered=0 ORDER BY occurred, rowid LIMIT 50
            """, (instance, bot, peer)).fetchall()
        return [MessageEvent(room, Account(room.provider, peer), ident, stamp, text)
                for ident, stamp, text in rows]

    def acknowledge(self, event):
        room = event.conversation
        if room.provider.platform != "bilibili" or room.kind is not ChatKind.PRIVATE or room.thread != "dm":
            raise ValueError("Invalid Bilibili DM acknowledgement")
        with self.transaction() as db:
            return db.execute("""
                UPDATE bili_dm_event SET delivered=1, text=''
                WHERE instance=? AND bot=? AND peer=? AND id=? AND delivered=0
            """, (room.provider.instance, room.bot, room.peer, event.message_id)).rowcount == 1


    def is_pending(self, event):
        room = event.conversation
        with self.transaction() as db:
            return db.execute("""
                SELECT 1 FROM bili_dm_event WHERE instance=? AND bot=? AND peer=? AND id=?
                AND delivered=0
            """, (room.provider.instance, room.bot, room.peer, event.message_id)).fetchone() is not None

    def source_current(self, event):
        room = event.conversation
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT 1 FROM bili_dm_event e
                WHERE e.instance=? AND e.bot=? AND e.peer=? AND e.id=?
                AND NOT EXISTS (
                    SELECT 1 FROM bili_dm_withdrawn w
                    WHERE w.instance=e.instance AND w.bot=e.bot AND w.peer=e.peer AND w.id=e.id
                )
            """, (room.provider.instance, room.bot, room.peer, event.message_id)).fetchone() is not None
