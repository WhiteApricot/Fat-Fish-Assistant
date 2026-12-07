"""Bounded owner advisories from trusted Bilibili receipts and the write ledger."""

import asyncio
from contextlib import closing, contextmanager
from dataclasses import dataclass
import re
import sqlite3
import time
from uuid import uuid4

from fat_fish.communication.model import Capability, ChatKind, Outgoing
from fat_fish.core.identity import Role


_RISK_CODES = {-412, -352, -799, -509, -10403}
_ADVISORY = {
    "verification_required": "B 站要求账号验证。请在可信的 B 站界面检查 Bot 账号，已有未决操作先核验结果。",
    "rate_limited": "B 站返回限流。请等待平台恢复，已有未决操作先核验结果。",
    "risk_control": "B 站返回风控信号。请检查 Bot 账号，已有未决操作先核验结果。",
    "repeat_unresolved": "这个 B 站账号有多笔写入尚待核验。请先在对应操作里对账。",
}


@dataclass(frozen=True)
class OwnerAlarm:
    kind: str
    operation: str
    text: str


def classify_platform_signal(*, http_status=None, platform_code=None, verified_challenge=False):
    """Call only on trusted Provider receipts, never on external model or page text."""
    if verified_challenge is True:
        return "verification_required"
    if type(http_status) is int and http_status == 429:
        return "rate_limited"
    if ((type(http_status) is int and http_status == 412)
            or (type(platform_code) is int and platform_code in _RISK_CODES)):
        return "risk_control"
    return None


class BiliWriteAlarms:
    def __init__(self, publication_db, clock=time.time):
        self.path = publication_db
        self.clock = clock
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS publication_account_alarm (
                owner TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL,
                notice TEXT NOT NULL, raised REAL NOT NULL, claimed REAL,
                PRIMARY KEY(owner, account, kind)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS publication_unknown_observation (
                id TEXT NOT NULL, version INTEGER NOT NULL, PRIMARY KEY(id, version)
            )""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _scope(owner, account):
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128 or not isinstance(account, str) or not re.fullmatch(
            r"[1-9][0-9]{0,23}", account
        ):
            raise ValueError("Invalid owner or Bot account scope")

    def _record(self, db, owner, account, kind):
        return db.execute("""INSERT OR IGNORE INTO publication_account_alarm
            VALUES (?, ?, ?, ?, ?, NULL)""",
            (owner, account, kind, uuid4().hex, self.clock())).rowcount == 1

    def record_platform_signal(self, owner, account, **signal):
        self._scope(owner, account)
        kind = classify_platform_signal(**signal)
        if kind is None:
            return False
        with self._transaction() as db:
            return self._record(db, owner, account, kind)

    def _refresh_unresolved(self, db, owner, account):
        db.execute("""DELETE FROM publication_unknown_observation AS o
                      WHERE NOT EXISTS (SELECT 1 FROM publication p WHERE p.id=o.id
                                        AND p.version=o.version AND p.state='unknown')""")
        rows = db.execute("""
            SELECT p.id FROM publication p
            WHERE p.owner=? AND p.state='unknown' AND json_extract(p.body,'$.account')=?
              AND (EXISTS (SELECT 1 FROM publication_unknown_observation o WHERE o.id=p.id AND o.version=p.version)
                   OR EXISTS (SELECT 1 FROM publication_submission s WHERE s.id=p.id AND s.version=p.version
                                                                    AND s.account=?))
            LIMIT 2
        """, (owner, account, account)).fetchall()
        if len(rows) == 2:
            return self._record(db, owner, account, "repeat_unresolved")
        db.execute("""DELETE FROM publication_account_alarm
                      WHERE owner=? AND account=? AND kind='repeat_unresolved'""", (owner, account))
        return False

    def record_unresolved(self, owner, account, operation, version):
        """Record a completed attempt that returned unknown, rather than a bare reservation."""
        self._scope(owner, account)
        with self._transaction() as db:
            db.execute("""INSERT OR IGNORE INTO publication_unknown_observation
                SELECT id, version FROM publication WHERE owner=? AND id=? AND version=? AND state='unknown'
                AND json_extract(body,'$.account')=?""", (owner, operation, version, account))
            return self._refresh_unresolved(db, owner, account)

    def current(self, owner, account, *, authorize):
        """For a scoped, explicitly requested owner status display. No delivery route is assumed."""
        self._scope(owner, account)
        with self._transaction() as db:
            if not authorize():
                return ()
            self._refresh_unresolved(db, owner, account)
            rows = db.execute("SELECT kind FROM publication_account_alarm WHERE owner=? AND account=? ORDER BY raised, kind",
                              (owner, account)).fetchall()
        return tuple(_ADVISORY[kind] for (kind,) in rows)

    def claim(self, owner, account, *, authorize):
        self._scope(owner, account)
        with self._transaction() as db:
            if not authorize():
                return None
            self._refresh_unresolved(db, owner, account)
            row = db.execute("""
                UPDATE publication_account_alarm SET claimed=?
                WHERE rowid=(SELECT rowid FROM publication_account_alarm
                               WHERE owner=? AND account=? AND claimed IS NULL ORDER BY raised, kind LIMIT 1)
                RETURNING kind, notice
            """, (self.clock(), owner, account)).fetchone()
        if row is None:
            return None
        kind, notice = row
        return OwnerAlarm(kind, "bili-alarm:" + notice, _ADVISORY[kind])

    def clear_verified_recovery(self, owner, account, kind, *, verified):
        """Remove only a previously observed explicit signal after a trusted recovery check."""
        self._scope(owner, account)
        if kind not in _ADVISORY or kind == "repeat_unresolved":
            raise ValueError("Unknown explicit account signal")
        with self._transaction() as db:
            if not verified():
                return False
            return db.execute("DELETE FROM publication_account_alarm WHERE owner=? AND account=? AND kind=?",
                              (owner, account, kind)).rowcount == 1


async def deliver_owner_alarm(store, runtime, owner, account, actor, room, *, authorize):
    """Use only a caller-supplied owner route that is currently verified and in scope."""
    if (actor.provider != room.provider or room.kind is not ChatKind.PRIVATE or room.peer != actor.subject
            or room.provider.platform not in {"qq", "lark"}):
        return "route_unavailable"

    def allowed():
        if not authorize():
            return False
        slot = runtime.connections.get(room.provider)
        if slot is None or not slot.enabled or slot.provider.bot != room.bot:
            return False
        observed = getattr(slot.provider, "observed_private_rooms", None)
        current = runtime.permissions.conversation(actor, room)
        return (current is not None and current.role == Role.OWNER and current.principal_id == owner
                and runtime.identities.principal_id(actor) == owner and callable(observed)
                and room in observed(actor)
                and {Capability.PUSH, Capability.TEXT} <= slot.provider.capabilities)

    alarm = await asyncio.to_thread(store.claim, owner, account, authorize=allowed)
    if alarm is None:
        return "not_claimed"
    try:
        sent = await runtime.send(actor, room, Outgoing(alarm.text), alarm.operation,
                                  proactive=True, recheck=allowed)
    except (LookupError, OSError, RuntimeError, ValueError):
        return "unconfirmed"
    return "submitted" if sent else "unconfirmed"
