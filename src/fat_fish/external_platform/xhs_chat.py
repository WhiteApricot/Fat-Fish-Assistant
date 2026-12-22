"""Persistent SQLite state for Xiaohongshu chat bindings, group policies, and cursors."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import secrets
import sqlite3
import time

from fat_fish.external_platform.xhs_interaction_evidence import native_id


@dataclass(frozen=True)
class ChatSettings:
    enabled: bool = False
    mode: str = "poll"  # "auto" or "poll"
    grade: str = "D"    # Verified runtime grade: "C", "D", or "off"


@dataclass(frozen=True)
class GroupRule:
    group_id: str
    allowed: bool = False
    mode: str = "readonly"  # "readonly" or "mention"
    memory: bool = False
    summary: bool = False


class XhsChatStore:
    def __init__(self, path, bot):
        self.path = path
        self.bot = native_id(bot)
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self._tx() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS xhs_chat_settings (
                    bot TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    grade TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS xhs_chat_cursor (
                    bot TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    conv_id TEXT NOT NULL,
                    max_store_id INTEGER NOT NULL,
                    initialized INTEGER NOT NULL,
                    updated REAL NOT NULL,
                    PRIMARY KEY (bot, kind, conv_id)
                );
                CREATE TABLE IF NOT EXISTS xhs_chat_seen (
                    bot TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    conv_id TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (bot, kind, conv_id, msg_id)
                );
                CREATE TABLE IF NOT EXISTS xhs_bind_challenge (
                    bot TEXT NOT NULL,
                    owner_principal TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    expires REAL NOT NULL,
                    PRIMARY KEY (bot, owner_principal)
                );
                CREATE TABLE IF NOT EXISTS xhs_bind_link (
                    bot TEXT NOT NULL,
                    target_id TEXT PRIMARY KEY,
                    owner_principal TEXT NOT NULL,
                    linked_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS xhs_group_rule (
                    bot TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    allowed INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    memory INTEGER NOT NULL,
                    summary INTEGER NOT NULL,
                    PRIMARY KEY (bot, group_id)
                );
                CREATE TABLE IF NOT EXISTS xhs_chat_access (
                    bot TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated REAL NOT NULL,
                    PRIMARY KEY (bot, user_id)
                );
            """)

    @contextmanager
    def _tx(self):
        con = sqlite3.connect(self.path, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def settings(self):
        with self._tx() as db:
            row = db.execute("SELECT enabled, mode, grade FROM xhs_chat_settings WHERE bot=?", (self.bot,)).fetchone()
        if not row:
            return ChatSettings()
        return ChatSettings(bool(row["enabled"]), row["mode"], row["grade"])

    def update_settings(self, *, enabled=None, mode=None, grade=None):
        cur = self.settings()
        nxt_enabled = cur.enabled if enabled is None else bool(enabled)
        nxt_mode = cur.mode if mode is None else mode
        nxt_grade = cur.grade if grade is None else grade
        if nxt_mode not in ("auto", "poll") or nxt_grade not in ("A+", "A", "B", "C", "D", "off"):
            raise ValueError("Invalid chat settings")
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO xhs_chat_settings VALUES(?,?,?,?)",
                       (self.bot, int(nxt_enabled), nxt_mode, nxt_grade))
        return ChatSettings(nxt_enabled, nxt_mode, nxt_grade)

    def create_invite(self, owner_principal, target_id, ttl=300):
        target = native_id(target_id)
        code = secrets.token_hex(4).upper()
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        expires = time.time() + max(30, min(int(ttl), 600))
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO xhs_bind_challenge VALUES(?,?,?,?,?)",
                       (self.bot, owner_principal, target, digest, expires))
        return code, expires

    def verify_link(self, target_id, code):
        target = native_id(target_id)
        digest = hashlib.sha256(str(code or "").strip().upper().encode("utf-8")).hexdigest()
        now = time.time()
        with self._tx() as db:
            row = db.execute(
                "SELECT owner_principal, code_hash, expires FROM xhs_bind_challenge WHERE bot=? AND target_id=?",
                (self.bot, target),
            ).fetchone()
            if not row or row["expires"] <= now or not secrets.compare_digest(row["code_hash"], digest):
                return None
            db.execute("DELETE FROM xhs_bind_challenge WHERE bot=? AND target_id=?", (self.bot, target))
            db.execute("INSERT OR REPLACE INTO xhs_bind_link VALUES(?,?,?,?)",
                       (self.bot, target, row["owner_principal"], now))
            return row["owner_principal"]

    def cancel_invite(self, owner_principal):
        with self._tx() as db:
            return db.execute("DELETE FROM xhs_bind_challenge WHERE bot=? AND owner_principal=?",
                              (self.bot, owner_principal)).rowcount > 0

    def unlink(self, owner_principal):
        with self._tx() as db:
            db.execute("DELETE FROM xhs_bind_challenge WHERE bot=? AND owner_principal=?", (self.bot, owner_principal))
            return db.execute("DELETE FROM xhs_bind_link WHERE bot=? AND owner_principal=?",
                              (self.bot, owner_principal)).rowcount > 0

    def bindings(self, owner_principal=None):
        with self._tx() as db:
            if owner_principal:
                rows = db.execute("SELECT target_id, owner_principal, linked_at FROM xhs_bind_link WHERE bot=? AND owner_principal=?",
                                  (self.bot, owner_principal)).fetchall()
            else:
                rows = db.execute("SELECT target_id, owner_principal, linked_at FROM xhs_bind_link WHERE bot=?",
                                  (self.bot,)).fetchall()
        return [dict(r) for r in rows]

    def set_group_rule(self, group_id, *, allowed=None, mode=None, memory=None, summary=None):
        gid = str(group_id or "").strip()
        if not gid or len(gid) > 64:
            raise ValueError("Invalid group ID")
        cur = self.get_group_rule(gid)
        nxt = GroupRule(
            group_id=gid,
            allowed=cur.allowed if allowed is None else bool(allowed),
            mode=cur.mode if mode is None else mode,
            memory=cur.memory if memory is None else bool(memory),
            summary=cur.summary if summary is None else bool(summary),
        )
        if nxt.mode not in ("readonly", "mention"):
            raise ValueError("Invalid group mode")
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO xhs_group_rule VALUES(?,?,?,?,?,?)",
                       (self.bot, nxt.group_id, int(nxt.allowed), nxt.mode, int(nxt.memory), int(nxt.summary)))
        return nxt

    def get_group_rule(self, group_id):
        with self._tx() as db:
            row = db.execute("SELECT group_id, allowed, mode, memory, summary FROM xhs_group_rule WHERE bot=? AND group_id=?",
                             (self.bot, str(group_id))).fetchone()
        if not row:
            return GroupRule(str(group_id))
        return GroupRule(row["group_id"], bool(row["allowed"]), row["mode"], bool(row["memory"]), bool(row["summary"]))

    def list_groups(self):
        with self._tx() as db:
            rows = db.execute("SELECT group_id, allowed, mode, memory, summary FROM xhs_group_rule WHERE bot=? ORDER BY group_id",
                              (self.bot,)).fetchall()
        return [GroupRule(r["group_id"], bool(r["allowed"]), r["mode"], bool(r["memory"]), bool(r["summary"])) for r in rows]

    def get_access(self, user_id):
        uid = native_id(user_id)
        with self._tx() as db:
            row = db.execute("SELECT state FROM xhs_chat_access WHERE bot=? AND user_id=?", (self.bot, uid)).fetchone()
        return row["state"] if row else "default"

    def set_access(self, user_id, state):
        uid = native_id(user_id)
        if state not in ("allow", "deny", "default"):
            raise ValueError("Invalid access state")
        with self._tx() as db:
            if state == "default":
                db.execute("DELETE FROM xhs_chat_access WHERE bot=? AND user_id=?", (self.bot, uid))
            else:
                db.execute("INSERT OR REPLACE INTO xhs_chat_access VALUES(?,?,?,?)", (self.bot, uid, state, time.time()))
        return state

    def is_dm_allowed(self, user_id):
        uid = native_id(user_id)
        state = self.get_access(uid)
        if state == "deny":
            return False
        if state == "allow":
            return True
        with self._tx() as db:
            row = db.execute("SELECT 1 FROM xhs_bind_link WHERE bot=? AND target_id=?", (self.bot, uid)).fetchone()
        return bool(row)

    def apply_messages(self, kind, conv_id, messages):
        """Record baseline on first sync; return only new, unseen inbound messages thereafter."""
        if kind not in ("private", "group") or not conv_id:
            raise ValueError("Invalid conversation scope")
        now = time.time()
        max_store = max((int(m.get("store_id") or 0) for m in messages), default=0)
        with self._tx() as db:
            cur = db.execute(
                "SELECT max_store_id, initialized FROM xhs_chat_cursor WHERE bot=? AND kind=? AND conv_id=?",
                (self.bot, kind, conv_id),
            ).fetchone()
            if not cur or not cur["initialized"]:
                for m in messages:
                    mid = str(m.get("id") or "")
                    if mid:
                        db.execute("INSERT OR IGNORE INTO xhs_chat_seen VALUES(?,?,?,?,?)",
                                   (self.bot, kind, conv_id, mid, now))
                db.execute("INSERT OR REPLACE INTO xhs_chat_cursor VALUES(?,?,?,?,1,?)",
                           (self.bot, kind, conv_id, max_store, now))
                return []
            prev_max = int(cur["max_store_id"])
            fresh = []
            for m in sorted(messages, key=lambda x: int(x.get("store_id") or 0)):
                mid = str(m.get("id") or "")
                if not mid or m.get("revoked") is True:
                    continue
                if m.get("sender_id") == self.bot:
                    continue
                inserted = db.execute("INSERT OR IGNORE INTO xhs_chat_seen VALUES(?,?,?,?,?)",
                                      (self.bot, kind, conv_id, mid, now)).rowcount
                if inserted and int(m.get("store_id") or 0) >= prev_max:
                    fresh.append(m)
            if max_store > prev_max:
                db.execute("UPDATE xhs_chat_cursor SET max_store_id=?, updated=? WHERE bot=? AND kind=? AND conv_id=?",
                           (max_store, now, self.bot, kind, conv_id))
            return fresh
