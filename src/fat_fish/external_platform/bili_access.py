"""Durable Bilibili admission and separate conversation grants."""

from contextlib import closing, contextmanager
import re
import sqlite3
import time

from fat_fish.external_platform.policy import Admission, Role, may_dm


class BiliAccessStore:
    def __init__(self, path, bot, clock=time.time):
        self.path = path
        self.bot = self._uid(bot)
        self.clock = clock
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS bili_access (
                    bot TEXT NOT NULL, peer TEXT NOT NULL, revision INTEGER NOT NULL,
                    explicit_read INTEGER NOT NULL, dm_grant INTEGER NOT NULL, revoked INTEGER NOT NULL,
                    mutual_until REAL NOT NULL DEFAULT 0, PRIMARY KEY(bot, peer)
                )
            """)

            columns = {row["name"] for row in db.execute("PRAGMA table_info(bili_access)")}
            if "dm_revision" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN dm_revision INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE bili_access SET dm_revision=revision WHERE dm_grant=1")
            if "recommend_grant" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN recommend_grant INTEGER NOT NULL DEFAULT 0")
            if "chat_binding" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN chat_binding TEXT NOT NULL DEFAULT ''")
            if "dm_suspended" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN dm_suspended INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _uid(value):
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", value):
            raise ValueError("Invalid Bilibili UID")
        return value

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _row(self, db, peer):
        return db.execute("SELECT * FROM bili_access WHERE bot=? AND peer=?", (self.bot, peer)).fetchone()

    def sync_chat_bindings(self, bindings):
        with self._transaction() as db:
            rows = db.execute("SELECT peer,chat_binding,revoked,dm_suspended FROM bili_access WHERE bot=?",
                              (self.bot,)).fetchall()
            known = {row["peer"]: row for row in rows}
            for peer in bindings.keys() | known.keys():
                row = known.get(peer)
                active = bindings.get(peer, "") if row is None or not (row["revoked"] or row["dm_suspended"]) else ""
                if active != (row["chat_binding"] if row is not None else ""):
                    db.execute("""
                        INSERT INTO bili_access
                            (bot,peer,revision,explicit_read,dm_grant,revoked,mutual_until,dm_revision,chat_binding)
                        VALUES (?,?,1,0,0,0,0,1,?)
                        ON CONFLICT(bot,peer) DO UPDATE SET revision=revision+1,
                            dm_revision=dm_revision+1, chat_binding=excluded.chat_binding
                    """, (self.bot, peer, active))

    def dm_grants(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return tuple(db.execute("""
                SELECT peer, dm_revision FROM bili_access WHERE bot=? AND (dm_grant=1 OR chat_binding!='') AND revoked=0
                ORDER BY peer
            """, (self.bot,)))

    def closed_dm_grants(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return tuple(db.execute("""
                SELECT peer, dm_revision FROM bili_access
                WHERE bot=? AND dm_revision>0 AND ((dm_grant=0 AND chat_binding='') OR revoked=1)
                ORDER BY peer
            """, (self.bot,)))

    def closed_dm_revision(self, peer):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT dm_revision FROM bili_access WHERE bot=? AND peer=? AND dm_revision>0
                  AND ((dm_grant=0 AND chat_binding='') OR revoked=1)
            """, (self.bot, peer)).fetchone()
        return row[0] if row else None

    def dm_state(self, peer):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT dm_revision, chat_binding FROM bili_access
                WHERE bot=? AND peer=? AND (dm_grant=1 OR chat_binding!='') AND revoked=0
            """, (self.bot, self._uid(peer))).fetchone()

    def dm_revision(self, peer):
        row = self.dm_state(peer)
        return row[0] if row else None

    def revision(self, peer):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT revision FROM bili_access WHERE bot=? AND peer=?", (self.bot, peer)).fetchone()
            return row[0] if row else 0

    def change(self, peer, action, *, authorize_owner):
        peer = self._uid(peer)
        if peer == self.bot or action not in {
                "grant-read", "grant-dm", "revoke-dm", "grant-recommend", "revoke-recommend", "revoke"}:
            raise ValueError("Invalid Bilibili grant")
        with self._transaction() as db:
            if not authorize_owner():
                raise PermissionError("Grant requires the authenticated owner")
            if action in {"grant-recommend", "revoke-recommend"}:
                return db.execute("""
                    INSERT INTO bili_access
                        (bot,peer,revision,explicit_read,dm_grant,revoked,mutual_until,dm_revision,recommend_grant)
                    VALUES (?, ?, 1, 0, 0, 0, 0, 0, ?)
                    ON CONFLICT(bot,peer) DO UPDATE SET revision=revision+1, recommend_grant=excluded.recommend_grant
                    RETURNING revision
                """, (self.bot, peer, action == "grant-recommend")).fetchone()[0]
            prior = self._row(db, peer)
            if action == "revoke-dm":
                return db.execute("""
                    INSERT INTO bili_access
                        (bot,peer,revision,explicit_read,dm_grant,revoked,dm_suspended)
                    VALUES (?,?,1,0,0,0,1)
                    ON CONFLICT(bot,peer) DO UPDATE SET revision=revision+1,
                      dm_revision=dm_revision+CASE WHEN dm_grant=1 OR chat_binding!='' THEN 1 ELSE 0 END,
                      dm_grant=0, chat_binding='', dm_suspended=1
                    RETURNING revision
                """, (self.bot, peer)).fetchone()[0]
            read = action == "grant-read" or (action != "revoke" and prior and prior["explicit_read"])
            dm = action == "grant-dm" or (action != "revoke" and prior and prior["dm_grant"])
            revoked = action == "revoke"
            return db.execute("""
                INSERT INTO bili_access (bot,peer,revision,explicit_read,dm_grant,revoked,mutual_until,dm_revision)
                VALUES (?, ?, 1, ?, ?, ?, 0, 1)
                ON CONFLICT(bot,peer) DO UPDATE SET revision=revision+1,
                    explicit_read=excluded.explicit_read,
                    dm_revision=dm_revision+CASE WHEN dm_grant!=excluded.dm_grant OR (excluded.revoked AND chat_binding!='') THEN 1 ELSE 0 END,
                    dm_grant=excluded.dm_grant,
                    revoked=excluded.revoked, mutual_until=0,
                    chat_binding=CASE WHEN excluded.revoked THEN '' ELSE chat_binding END,
                    dm_suspended=CASE WHEN excluded.revoked THEN 1 WHEN ? THEN 0 ELSE dm_suspended END,
                    recommend_grant=CASE WHEN excluded.revoked THEN 0 ELSE recommend_grant END
                RETURNING revision
            """, (self.bot, peer, bool(read), bool(dm), revoked, action == "grant-dm")).fetchone()[0]

    def observe_relationship(self, peer, *, authenticated_bot, bot_follows, peer_follows, revision,
                             authorize=None):
        """Called only with an authenticated Provider observation of both directions."""
        peer = self._uid(peer)
        if (peer == self.bot or authenticated_bot != self.bot or type(bot_follows) is not bool
                or type(peer_follows) is not bool):
            raise PermissionError("Unverified Bilibili relationship")
        with self._transaction() as db:
            if authorize is not None and not authorize():
                raise PermissionError("Relationship observation revoked")
            row = self._row(db, peer)
            if (row and row["revoked"]) or revision != (row["revision"] if row else 0):
                return False
            until = self.clock() + 120 if bot_follows and peer_follows else 0
            db.execute("""
                INSERT INTO bili_access (bot,peer,revision,explicit_read,dm_grant,revoked,mutual_until,dm_revision)
                VALUES (?, ?, 1, 0, 0, 0, ?, 0)
                ON CONFLICT(bot,peer) DO UPDATE SET mutual_until=excluded.mutual_until, revision=revision+1
            """, (self.bot, peer, until))
            return True

    def resolve(self, peer, *, authenticated, owner=False, reachable=False):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = self._row(db, peer)
        admission = Admission(authenticated=authenticated, owner=owner,
                              explicit_grant=bool(row and (row["explicit_read"] or row["dm_grant"])),
                              verified_mutual=bool(row and row["mutual_until"] > self.clock()),
                              revoked=bool(row and row["revoked"]))
        conversation_granted = bool(row and (row["dm_grant"] or row["chat_binding"]))
        return {
            "role": admission.role.value,
            "verified_mutual": admission.verified_mutual,
            "explicit_grant": admission.explicit_grant,
            "revoked": admission.revoked,
            "recommend_granted": bool(row and row["recommend_grant"] and admission.role is Role.ADMITTED),
            "revision": row["revision"] if row else 0,
            "may_read": admission.role in {Role.OWNER, Role.ADMITTED} and
                        (owner or admission.verified_mutual or bool(row and row["explicit_read"])),
            "dm_granted": conversation_granted,
            "may_reply": may_dm(admission, conversation_granted=conversation_granted,
                                reachable=reachable, proactive=False),
            "may_contact": may_dm(admission, conversation_granted=bool(row and row["dm_grant"]),
                                  reachable=reachable, proactive=True),
        }

    def has_explicit_permissions(self, peer):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = self._row(db, peer)
            return bool(row and (row["explicit_read"] or row["dm_grant"] or row["recommend_grant"]))
