"""Durable Bilibili admission and separate conversation grants."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import Enum
import re
import sqlite3
import time

from fat_fish.core.identity import Role


class BiliRole(str, Enum):
    OWNER = "owner"
    ASSISTANT_USER = "assistant_user"
    STRANGER = "stranger"


@dataclass(frozen=True)
class BiliPeerIdentity:
    role: BiliRole
    principal: str | None = None
    blocked: bool = False


def resolve_bili_identity(runtime, bot, peer, *, authenticated, bot_follows=False, provider=None):
    if not authenticated or peer == bot or not isinstance(peer, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", peer):
        return BiliPeerIdentity(BiliRole.STRANGER, blocked=True)
    if provider is None:
        providers = [address for address, slot in tuple(getattr(runtime, "connections", {}).items())
                     if address.platform == "bilibili" and slot.enabled and slot.provider.bot == bot]
        if len(providers) > 1:
            return BiliPeerIdentity(BiliRole.STRANGER, blocked=True)
        if providers:
            provider = providers[0]
    find = getattr(getattr(runtime, "identities", None), "verified_bilibili_identity", None)
    principal, role, linked_chat = find(peer, provider) if callable(find) else (None, Role.VISITOR, False)
    if role == Role.BLOCKED:
        return BiliPeerIdentity(BiliRole.STRANGER, blocked=True)
    if principal is not None and role == Role.OWNER:
        return BiliPeerIdentity(BiliRole.OWNER, principal)
    if (principal is not None and role >= Role.MEMBER and linked_chat) or bot_follows is True:
        return BiliPeerIdentity(BiliRole.ASSISTANT_USER, principal if linked_chat else None)
    return BiliPeerIdentity(BiliRole.STRANGER)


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
            if "bot_follows" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN bot_follows INTEGER NOT NULL DEFAULT 0")
            if "relationship_until" not in columns:
                db.execute("ALTER TABLE bili_access ADD COLUMN relationship_until REAL NOT NULL DEFAULT 0")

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
                SELECT peer, dm_revision FROM bili_access WHERE bot=? AND revoked=0 AND dm_suspended=0
                    AND chat_binding!=''
                ORDER BY peer
            """, (self.bot,)))

    def closed_dm_grants(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return tuple(db.execute("""
                SELECT peer, dm_revision FROM bili_access
                WHERE bot=? AND dm_revision>0 AND (revoked=1 OR dm_suspended=1 OR chat_binding='')
                ORDER BY peer
            """, (self.bot,)))

    def closed_dm_revision(self, peer):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT dm_revision FROM bili_access WHERE bot=? AND peer=? AND dm_revision>0
                  AND (revoked=1 OR dm_suspended=1 OR chat_binding='')
            """, (self.bot, peer)).fetchone()
        return row[0] if row else None

    def dm_state(self, peer):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT dm_revision, chat_binding FROM bili_access
                WHERE bot=? AND peer=? AND revoked=0 AND dm_suspended=0 AND chat_binding!=''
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
                      dm_revision=dm_revision+CASE WHEN dm_grant=1 OR chat_binding!='' OR bot_follows=1 THEN 1 ELSE 0 END,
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
                    dm_revision=dm_revision+CASE WHEN dm_grant!=excluded.dm_grant
                        OR (excluded.revoked AND (chat_binding!='' OR bot_follows=1)) THEN 1 ELSE 0 END,
                    dm_grant=excluded.dm_grant,
                    revoked=excluded.revoked, mutual_until=0, bot_follows=0, relationship_until=0,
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
            expires = self.clock() + 120
            mutual_until = expires if bot_follows and peer_follows else 0
            db.execute("""
                INSERT INTO bili_access (bot,peer,revision,explicit_read,dm_grant,revoked,mutual_until,dm_revision,
                    bot_follows,relationship_until)
                VALUES (?, ?, 1, 0, 0, 0, ?, ?, ?, ?)
                ON CONFLICT(bot,peer) DO UPDATE SET mutual_until=excluded.mutual_until,
                    bot_follows=excluded.bot_follows, relationship_until=excluded.relationship_until,
                    revision=revision+1
            """, (self.bot, peer, mutual_until, int(bot_follows), bot_follows, expires))
            return True

    def resolve(self, peer, *, authenticated, owner=False, identity=None, reachable=False):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = self._row(db, peer)
        now = self.clock()
        verified_follow = bool(row and row["relationship_until"] > now and row["bot_follows"])
        role = (identity.role if identity is not None else BiliRole.OWNER if owner else BiliRole.STRANGER)
        revoked = bool((row and row["revoked"]) or (identity is not None and identity.blocked))
        if not authenticated or revoked or peer == self.bot:
            role = BiliRole.STRANGER
        elif role == BiliRole.STRANGER and verified_follow:
            role = BiliRole.ASSISTANT_USER
        admitted = role in {BiliRole.OWNER, BiliRole.ASSISTANT_USER}
        conversation_granted = role == BiliRole.OWNER and not bool(row and row["dm_suspended"])
        return {
            "role": role.value,
            "verified_mutual": bool(row and row["mutual_until"] > now),
            "bot_follows": verified_follow,
            "relationship_current": bool(row and row["relationship_until"] > now),
            "explicit_grant": bool(row and (row["explicit_read"] or row["dm_grant"])),
            "revoked": revoked,
            "recommend_granted": bool(row and row["recommend_grant"] and admitted),
            "revision": row["revision"] if row else 0,
            "may_read": admitted,
            "dm_granted": conversation_granted,
            "may_reply": conversation_granted and reachable,
            "may_contact": bool(conversation_granted and reachable and row and row["chat_binding"]),
        }

    def has_explicit_permissions(self, peer):
        peer = self._uid(peer)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = self._row(db, peer)
            return bool(row and (row["explicit_read"] or row["dm_grant"] or row["recommend_grant"]))
