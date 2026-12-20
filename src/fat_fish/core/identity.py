"""Persistent identity bindings and scope grants for authenticated adapters."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from enum import IntEnum
import hashlib
import secrets
import sqlite3
import time
import json
from threading import Lock
from uuid import uuid4

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId


class Role(IntEnum):
    BLOCKED = -1
    VISITOR = 0
    MEMBER = 1
    ADMIN = 2
    OWNER = 3

    @property
    def label(self):
        return ("已封禁", "访客", "普通成员", "全局管理员", "主人")[self + 1]


class PlatformAccountAlreadyLinked(ValueError):
    pass


class IdentityDirectory:
    def __init__(self, path, *, clock=time.time):
        self.path = path
        self.clock = clock
        self._schema_lock = Lock()
        self._ready = False
        self._native_access = {}
        self._native_access_lock = Lock()
        self._verified_native_scope = ContextVar("verified_native_scope", default=None)

    @contextmanager
    def transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            if not self._ready:
                with self._schema_lock:
                    if not self._ready:
                        db.execute("PRAGMA journal_mode=WAL")
                        self._initialize(db)
                        db.commit()
                        self._ready = True
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _initialize(self, db):
        db.executescript(f"""
            CREATE TABLE IF NOT EXISTS people (
                id TEXT PRIMARY KEY CHECK(id=principal_id),
                principal_id TEXT NOT NULL UNIQUE,
                role INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS sole_owner ON people(role) WHERE role={int(Role.OWNER)};
            CREATE TABLE IF NOT EXISTS accounts (address TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS identity_bindings (
                binding_id TEXT PRIMARY KEY,
                principal_id TEXT NOT NULL REFERENCES people(principal_id),
                address TEXT NOT NULL REFERENCES accounts(address),
                verification_status TEXT NOT NULL CHECK(verification_status='verified'),
                verification_method TEXT NOT NULL,
                verified_at REAL NOT NULL,
                created_at REAL NOT NULL,
                revoked_at REAL,
                issued_by TEXT,
                revoked_by TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_identity_binding
                ON identity_bindings(address) WHERE revoked_at IS NULL;
            CREATE TABLE IF NOT EXISTS retired_accounts (address TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS identity_cleanup_outbox (
                principal_id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                remaining INTEGER NOT NULL DEFAULT 15
            );
            CREATE TABLE IF NOT EXISTS owner_challenges (
                digest TEXT PRIMARY KEY, address TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS identity_audit (
                audit_id TEXT PRIMARY KEY, action TEXT NOT NULL,
                actor TEXT, target TEXT NOT NULL, principal_id TEXT, occurred_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invitations (
                digest TEXT PRIMARY KEY, address TEXT NOT NULL,
                person TEXT NOT NULL REFERENCES people(id), issuer TEXT NOT NULL,
                expires REAL NOT NULL, issuer_address TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS identity_binding_outbox (
                id TEXT PRIMARY KEY, context TEXT NOT NULL,
                binding_id TEXT NOT NULL REFERENCES identity_bindings(binding_id) ON DELETE CASCADE,
                expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS platform_link_codes (
                digest TEXT PRIMARY KEY, issuer_address TEXT NOT NULL UNIQUE,
                principal_id TEXT NOT NULL REFERENCES people(principal_id) ON DELETE CASCADE,
                expires REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS identity_room_history ON identity_audit(target,action);
            CREATE TABLE IF NOT EXISTS command_undo (
                revision INTEGER PRIMARY KEY, actor TEXT NOT NULL, principal TEXT NOT NULL,
                scope TEXT NOT NULL, command TEXT NOT NULL, payload TEXT NOT NULL,
                issued REAL NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocked_roles (
                principal TEXT PRIMARY KEY REFERENCES people(principal_id) ON DELETE CASCADE,
                binding TEXT NOT NULL, role INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rooms (
                address TEXT PRIMARY KEY, mode TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trusted_qq_rooms (
                address TEXT PRIMARY KEY REFERENCES rooms(address) ON DELETE CASCADE,
                revision TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS account_members (
                room TEXT NOT NULL REFERENCES rooms(address) ON DELETE CASCADE,
                address TEXT NOT NULL REFERENCES accounts(address) ON DELETE CASCADE,
                moderator INTEGER NOT NULL DEFAULT 0 CHECK(moderator IN (0,1)),
                PRIMARY KEY(room, address)
            );
            CREATE TABLE IF NOT EXISTS account_room_blocks (
                room TEXT NOT NULL REFERENCES rooms(address) ON DELETE CASCADE,
                address TEXT NOT NULL,
                PRIMARY KEY(room, address)
            );
        """)
        invitation_fields = {row[1] for row in db.execute("PRAGMA table_info(invitations)")}
        if "context" not in invitation_fields:
            db.execute("ALTER TABLE invitations ADD COLUMN context TEXT")
        if "issued_at" not in invitation_fields:
            db.execute("ALTER TABLE invitations ADD COLUMN issued_at REAL")
        if "target_principal" not in invitation_fields:
            db.execute("ALTER TABLE invitations ADD COLUMN target_principal TEXT")
        for table in ("invitations", "identity_binding_outbox", "platform_link_codes"):
            if "native_bot" not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} ADD COLUMN native_bot TEXT")

    def require_native_access(self, provider):
        with self._native_access_lock:
            self._native_access.setdefault(provider, {})

    def set_native_access(self, account, room, *, allowed):
        """Keep short-lived capabilities reported by the active native provider."""
        if account.provider != room.provider:
            raise ValueError("Native access belongs to another provider")
        with self._native_access_lock:
            rows = self._native_access.setdefault(room.provider, {})
            key = (room.storage_key, account.storage_key)
            rows.pop(key, None)
            rows[key] = (time.monotonic() + 300, allowed is True)
            if len(rows) > 8192:
                rows.pop(next(iter(rows)))

    @contextmanager
    def verified_native_scope(self, account, room, verify):
        """Apply a provider's live, recipient-scoped grant during one trusted call."""
        if account.provider != room.provider or room.kind is not ChatKind.PRIVATE or account.subject != room.peer:
            raise ValueError("Invalid private native access scope")
        token = self._verified_native_scope.set((account, room, verify))
        try:
            yield
        finally:
            self._verified_native_scope.reset(token)

    @contextmanager
    def verified_lark_moderator(self, account, room, verify):
        """A live Feishu role lasts for this panel request only, never for subsequent chat commands."""
        if account.provider != room.provider or room.provider.platform != "lark" or room.kind is not ChatKind.GROUP:
            raise ValueError("Invalid Feishu moderator scope")
        active = True
        token = self._verified_native_scope.set((account, room, lambda: active and verify()))
        try:
            yield
        finally:
            active = False
            self._verified_native_scope.reset(token)

    def _native_permission(self, account, room):
        scope = self._verified_native_scope.get()
        if scope is not None and (account, room) == scope[:2]:
            return bool(scope[2]())
        with self._native_access_lock:
            rows = self._native_access.get(room.provider)
            if rows is None:
                return None
            entry = rows.get((room.storage_key, account.storage_key))
            if entry is None and room.provider.platform == "lark":
                # An organization login in one private chat is not a policy for
                # other accounts or groups. Preserve explicit Feishu roles.
                return None
            return bool(entry and entry[0] > time.monotonic() and entry[1])

    def _room_admin(self, db, actor, room, global_role):
        if actor.provider != room.provider or global_role == Role.BLOCKED:
            return False
        native = self._native_permission(actor, room)
        if native is not None or global_role >= Role.ADMIN:
            return bool((native or global_role >= Role.ADMIN)
                        and db.execute("SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()
                        and not db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?",
                                           (room.storage_key, actor.storage_key)).fetchone())
        row = db.execute("""SELECT moderator FROM account_members WHERE room=? AND address=?
            AND NOT EXISTS (SELECT 1 FROM account_room_blocks b
                            WHERE b.room=account_members.room AND b.address=account_members.address)""",
                         (room.storage_key, actor.storage_key)).fetchone()
        return bool(row and global_role >= Role.MEMBER and (global_role >= Role.ADMIN or row[0]))

    def change_room_moderator(self, actor, room, target, *, grant, from_global=False, expected=None, undo_scope=None):
        if room.kind is not ChatKind.GROUP or target.provider != room.provider:
            raise ValueError("Invalid group account")
        with self.transaction(write=True) as db:
            _, actor_role, principal = self._lookup_identity(db, actor)
            _, target_role = self._lookup(db, target)
            permitted = (actor.provider == room.provider and db.execute(
                "SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()) if from_global else (
                self._room_admin(db, actor, room, actor_role))
            if actor_role < Role.ADMIN or not permitted or target_role >= Role.OWNER:
                raise PermissionError("Room moderator assignment denied")
            if target_role < Role.MEMBER:
                raise PermissionError("Target has no verified member role")
            if expected is not None:
                latest = db.execute("SELECT max(rowid) FROM identity_audit").fetchone()[0]
                if latest != expected:
                    raise ValueError("Authorization changed after the grant")
            prior = db.execute("SELECT moderator FROM account_members WHERE room=? AND address=?",
                               (room.storage_key, target.storage_key)).fetchone()
            if prior and bool(prior[0]) == grant:
                return None
            if from_global and grant:
                db.execute("""INSERT INTO account_members VALUES (?,?,1)
                    ON CONFLICT(room,address) DO UPDATE SET moderator=1""", (room.storage_key, target.storage_key))
            elif not db.execute("UPDATE account_members SET moderator=? WHERE room=? AND address=?",
                                (grant, room.storage_key, target.storage_key)).rowcount:
                raise PermissionError("Target is outside this room")
            self._audit(db, "room-moderator-grant" if grant else "room-moderator-revoke",
                        target.storage_key, actor=actor.storage_key, principal=principal)
            revision = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            self._store_undo(db, actor, undo_scope, "role",
                             ["moderator", target.storage_key, room.storage_key, prior[0] if prior else None])
            return revision

    def room_moderators(self, actor, room):
        with self.transaction() as db:
            _, role = self._lookup(db, actor)
            if actor.provider != room.provider or (
                    role < Role.ADMIN and not self._room_admin(db, actor, room, role)):
                raise PermissionError("Room administrator required")
            rows = db.execute("""SELECT m.address FROM account_members m JOIN identity_bindings b USING(address)
                JOIN people p USING(principal_id) WHERE m.room=? AND b.revoked_at IS NULL
                AND (p.role>=? OR (p.role=? AND m.moderator=1))
                AND NOT EXISTS (SELECT 1 FROM account_room_blocks x WHERE x.room=m.room AND x.address=m.address)
                ORDER BY m.address""",
                              (room.storage_key, Role.ADMIN, Role.MEMBER))
            return [json.loads(row[0])[2] for row in rows]

    def remove_room_moderator_grants(self, actor, provider, bot, target, *, undo_scope=None):
        if actor.provider != provider or target.provider != provider:
            raise ValueError("Room grants belong to a different provider")
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, actor)
            if role < Role.ADMIN or self._lookup(db, target)[1] == Role.OWNER:
                raise PermissionError("Group moderator assignment denied")
            rooms = [address for address, in db.execute("""SELECT room FROM account_members
                WHERE address=? AND moderator=1""", (target.storage_key,))
                     if json.loads(address)[:3] == [provider.platform, provider.instance, bot]]
            db.executemany("UPDATE account_members SET moderator=0 WHERE room=? AND address=?",
                           ((room, target.storage_key) for room in rooms))
            if rooms:
                self._audit(db, "room-moderator-revoke-all", target.storage_key,
                            actor=actor.storage_key, principal=principal)
                self._store_undo(db, actor, undo_scope, "role", ["moderators", target.storage_key, rooms])
            return rooms

    def is_room_blocked(self, room, account):
        with self.transaction() as db:
            return bool(db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?",
                                   (room.storage_key, account.storage_key)).fetchone())

    def change_room_block(self, actor, room, target, *, blocked, undo_scope=None):
        if room.kind is not ChatKind.GROUP or target.provider != room.provider or target == actor:
            raise ValueError("Invalid room block target")
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, actor)
            _, target_role = self._lookup(db, target)
            if (not self._room_admin(db, actor, room, role) or target_role >= Role.ADMIN
                    or (role < Role.ADMIN and db.execute(
                        "SELECT 1 FROM account_members WHERE room=? AND address=? AND moderator=1",
                        (room.storage_key, target.storage_key)).fetchone())):
                raise PermissionError("Room block authorization denied")
            params = room.storage_key, target.storage_key
            if bool(db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?", params).fetchone()) == blocked:
                return False
            if blocked:
                db.execute("INSERT OR IGNORE INTO account_room_blocks VALUES (?,?)", params)
            else:
                db.execute("DELETE FROM account_room_blocks WHERE room=? AND address=?", params)
            self._audit(db, "room-block" if blocked else "room-unblock", target.storage_key,
                        actor=actor.storage_key, principal=principal)

            self._store_undo(db, actor, undo_scope, "blacklist", ["block", *params, not blocked])
            return True

    def room_blocked_accounts(self, actor, room):
        with self.transaction() as db:
            _, role = self._lookup(db, actor)
            if not self._room_admin(db, actor, room, role):
                raise PermissionError("Room moderator required")
            return [json.loads(row[0])[2] for row in db.execute(
                "SELECT address FROM account_room_blocks WHERE room=? ORDER BY address", (room.storage_key,))]

    def owner_account(self):
        with self.transaction() as db:
            row = db.execute("""SELECT address FROM identity_bindings JOIN people USING(principal_id)
                WHERE role=? AND revoked_at IS NULL ORDER BY identity_bindings.created_at, binding_id LIMIT 1""",
                             (Role.OWNER,)).fetchone()
        if row is None:
            return None
        platform, instance, subject = json.loads(row[0])
        return Account(ProviderId(platform, instance), subject)

    def issue_owner_challenge(self, target):
        """Issue a one-time challenge for an authenticated private account."""
        token = secrets.token_urlsafe(32)
        with self.transaction(write=True) as db:
            if db.execute("SELECT 1 FROM people WHERE role=?", (Role.OWNER,)).fetchone():
                raise PermissionError("Owner setup is unavailable")
            now = self.clock()
            db.execute("DELETE FROM owner_challenges WHERE expires<=? OR address=?",
                       (now, target.storage_key))
            db.execute("INSERT INTO owner_challenges VALUES (?,?,?)",
                       (self._digest(token), target.storage_key, now + 300))
            self._audit(db, "owner-setup-issued", target.storage_key, actor=target.storage_key)
        return token

    def confirm_owner_challenge(self, target, token):
        """Activate the sole Owner under the same transaction as account binding."""
        with self.transaction(write=True) as db:
            row = db.execute("SELECT address,expires FROM owner_challenges WHERE digest=?",
                             (self._digest(token),)).fetchone()
            if not row or row[0] != target.storage_key or row[1] <= self.clock():
                raise PermissionError("Invalid or expired owner challenge")
            if db.execute("SELECT 1 FROM people WHERE role=?", (Role.OWNER,)).fetchone():
                raise PermissionError("Owner setup is unavailable")
            if self._lookup(db, target)[0] is not None:
                raise PermissionError("Target already has an identity")
            principal = self._create_person(db, Role.OWNER)
            self._bind(db, row[0], principal, "provider-owner-setup")
            db.execute("DELETE FROM owner_challenges")
            self._audit(db, "owner-setup", row[0], actor=row[0], principal=principal)
            return principal

    def _create_person(self, db, role):
        principal = str(uuid4())
        db.execute("INSERT INTO people (id,role,principal_id,created_at) VALUES (?,?,?,?)",
                   (principal, role, principal, self.clock()))
        return principal

    def _audit(self, db, action, target, *, actor=None, principal=None):
        db.execute("INSERT INTO identity_audit VALUES (?,?,?,?,?,?)",
                   (str(uuid4()), action, actor, target, principal, self.clock()))

    def observe(self, account, *, room=None):
        """Register an authenticated first contact with no chat permissions."""
        with self.transaction(write=True) as db:
            person, _, principal = self._lookup_identity(db, account)
            if person or db.execute("SELECT 1 FROM retired_accounts WHERE address=?",
                                    (account.storage_key,)).fetchone():
                return principal
            if not db.execute("SELECT 1 FROM people WHERE role=?", (Role.OWNER,)).fetchone():
                return None
            if room is not None and (room.kind is not ChatKind.GROUP or room.provider != account.provider
                    or not db.execute("SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()
                    or db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?",
                                  (room.storage_key, account.storage_key)).fetchone()):
                return None
            principal = self._create_person(db, Role.VISITOR)
            self._bind(db, account.storage_key, principal, "provider-first-contact")
            return principal

    @staticmethod
    def _platform_bindings(db, principal, platform):
        return db.execute("""SELECT address FROM identity_bindings
            WHERE principal_id=? AND revoked_at IS NULL AND json_extract(address, '$[0]')=?
            ORDER BY address""", (principal, platform)).fetchall()

    def platform_accounts(self, principal, platform):
        with self.transaction() as db:
            addresses = self._platform_bindings(db, principal, platform)
        return tuple(Account(ProviderId(name, instance), subject)
                     for (address,) in addresses for name, instance, subject in [json.loads(address)])

    def _bind(self, db, address, person, method, *, issuer=None):
        if self._platform_bindings(db, person, json.loads(address)[0]):
            raise PlatformAccountAlreadyLinked("Only one account per platform can be linked")
        now = self.clock()
        db.execute("INSERT OR IGNORE INTO accounts(address) VALUES (?)", (address,))
        binding = str(uuid4())
        db.execute("""INSERT INTO identity_bindings
            (binding_id,principal_id,address,verification_status,verification_method,
             verified_at,created_at,issued_by) VALUES (?,?,?,'verified',?,?,?,?)""",
                   (binding, person, address, method, now, now, issuer))
        return binding

    def admit_native_member(self, account, room):
        """Enroll a private contact after current provider membership verification."""
        if (room.kind is not ChatKind.PRIVATE or room.peer != account.subject
                or room.provider != account.provider or not self._native_permission(account, room)):
            raise PermissionError("Verified native membership required")
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, account)
            if role == Role.BLOCKED or db.execute(
                    "SELECT 1 FROM retired_accounts WHERE address=?", (account.storage_key,)).fetchone():
                return principal
            if principal is None:
                principal = self._create_person(db, Role.MEMBER)
                self._bind(db, account.storage_key, principal, "provider-native-member")
            elif role == Role.VISITOR:
                db.execute("UPDATE people SET role=? WHERE principal_id=?", (Role.MEMBER, principal))
            else:
                return principal
            self._audit(db, "native-member", account.storage_key, principal=principal)
            return principal

    @staticmethod
    def _lookup_identity(db, account):
        row = db.execute(
            """SELECT id,role,principal_id FROM identity_bindings JOIN people USING(principal_id)
               WHERE address=? AND revoked_at IS NULL""",
            (account.storage_key,),
        ).fetchone()
        return (row[0], Role(row[1]), row[2]) if row else (None, Role.VISITOR, None)

    def _lookup(self, db, account):
        return self._lookup_identity(db, account)[:2]

    def resolve(self, account):
        with self.transaction() as db:
            return self._lookup(db, account)

    def principal_id(self, account):
        with self.transaction() as db:
            return self._lookup_identity(db, account)[2]

    def resolve_principal(self, account):
        with self.transaction() as db:
            _, role, principal = self._lookup_identity(db, account)
            if principal is not None:
                return principal, role
            retired = db.execute("SELECT 1 FROM retired_accounts WHERE address=?", (account.storage_key,)).fetchone()
            return (None, Role.BLOCKED if retired else Role.VISITOR)

    def active_binding_id(self, account, principal):
        """Distinguish a re-link from the original grant, even when the principal is unchanged."""
        with self.transaction() as db:
            row = db.execute("""SELECT binding_id FROM identity_bindings
                             WHERE address=? AND principal_id=? AND revoked_at IS NULL""",
                             (account.storage_key, principal)).fetchone()
            return row[0] if row else None

    def verified_chat_bindings(self, provider, *, minimum_role=Role.MEMBER):
        with self.transaction() as db:
            rows = db.execute("""
                SELECT address, binding_id FROM identity_bindings JOIN people USING(principal_id)
                WHERE revoked_at IS NULL AND role>=? AND verification_method='adapter-invitation'
            """, (minimum_role,)).fetchall()
        return {subject: ident for address, ident in rows
                for platform, instance, subject in (json.loads(address),)
                if (platform, instance) == (provider.platform, provider.instance)}

    def verified_bilibili_identity(self, peer, provider=None):
        """Return the Bilibili binding's current principal, role and active chat linkage."""
        with self.transaction() as db:
            address = Account(provider, peer).storage_key if provider is not None else None
            blocked = db.execute("""
                SELECT 1 FROM retired_accounts WHERE json_extract(address,'$[0]')='bilibili'
                    AND json_extract(address,'$[2]')=? AND (? IS NULL OR address=?)
            """, (peer, address, address)).fetchone()
            rows = db.execute("""
                SELECT b.principal_id, p.role, b.verification_method,
                    EXISTS(SELECT 1 FROM identity_bindings c WHERE c.principal_id=b.principal_id
                        AND c.revoked_at IS NULL AND json_extract(c.address,'$[0]') IN ('qq','lark'))
                FROM identity_bindings b JOIN people p USING(principal_id)
                WHERE b.revoked_at IS NULL AND json_extract(b.address,'$[0]')='bilibili'
                    AND json_extract(b.address,'$[2]')=? AND (? IS NULL OR b.address=?)
            """, (peer, address, address)).fetchall()
        if blocked or any(role == Role.BLOCKED for _, role, _, _ in rows):
            return None, Role.BLOCKED, False
        verified = {(principal, Role(role), bool(linked)) for principal, role, method, linked in rows
                    if method in {"adapter-invitation", "platform-link-code", "provider-owner-setup"}}
        if len(verified) == 1:
            return next(iter(verified))
        return None, Role.BLOCKED if verified else Role.VISITOR, False

    def accounts_for(self, principal, provider):
        with self.transaction() as db:
            addresses = db.execute("""SELECT address FROM identity_bindings JOIN people USING(principal_id)
                WHERE principal_id=? AND revoked_at IS NULL""", (principal,)).fetchall()
        accounts = []
        for (address,) in addresses:
            platform, instance, subject = json.loads(address)
            if (platform, instance) == (provider.platform, provider.instance):
                accounts.append(Account(provider, subject))
        return accounts

    def accounts_with_role(self, provider, role):
        with self.transaction() as db:
            addresses = db.execute("""SELECT address FROM identity_bindings JOIN people USING(principal_id)
                WHERE role=? AND revoked_at IS NULL ORDER BY address""", (role,)).fetchall()
        accounts = []
        for (address,) in addresses:
            platform, instance, subject = json.loads(address)
            if (platform, instance) == (provider.platform, provider.instance):
                accounts.append(Account(provider, subject))
        return accounts

    def provision(self, actor, account, role, *, expected=None, capture_revision=False, undo_scope=None, operation="role"):
        """Local operator entry point. Actor comes from a trusted auth boundary."""
        role = Role(role)
        if role not in {Role.MEMBER, Role.ADMIN, Role.BLOCKED} and not (role == Role.VISITOR and expected is not None):
            raise ValueError("Invalid provisioned role")
        with self.transaction(write=True) as db:
            authority = self._lookup(db, actor)[1]
            principal, current = self._lookup(db, account)
            if authority != Role.OWNER and (authority != Role.ADMIN
                    or current >= Role.ADMIN or role == Role.ADMIN):
                raise PermissionError("Insufficient authority to grant this role")
            if current == Role.OWNER:
                raise PermissionError("Owner binding is protected")
            if expected is not None and authority != Role.OWNER:
                raise PermissionError("Owner authorization required to revoke a global grant")
            if capture_revision and current == Role.BLOCKED and role == Role.ADMIN:
                raise PermissionError("Blocked accounts cannot become global administrators")
            if principal is None:
                raise PermissionError("Account has not verified its identity")
            if expected is not None and db.execute("SELECT max(rowid) FROM identity_audit").fetchone()[0] != expected:
                raise ValueError("Authorization changed after the grant")
            binding = db.execute("SELECT binding_id FROM identity_bindings WHERE address=? AND revoked_at IS NULL",
                                 (account.storage_key,)).fetchone()[0]
            saved = db.execute("SELECT binding, role FROM blocked_roles WHERE principal=?", (principal,)).fetchone()
            if operation == "unblock":
                if current != Role.BLOCKED:
                    raise PermissionError("Account is not blocked")
                role = Role.MEMBER if saved == (binding, Role.MEMBER) else Role.VISITOR
            if operation == "globaladmin" and role == Role.MEMBER and current != Role.ADMIN:
                raise PermissionError("Account is not an administrator")
            if role == current and undo_scope:
                return (current, None) if capture_revision else principal
            if role == Role.BLOCKED and current != Role.BLOCKED:
                db.execute("INSERT OR REPLACE INTO blocked_roles VALUES (?,?,?)", (principal, binding, current))
            elif role != Role.BLOCKED:
                db.execute("DELETE FROM blocked_roles WHERE principal=?", (principal,))
            db.execute("UPDATE people SET role=? WHERE id=?", (role, principal))
            db.execute("DELETE FROM retired_accounts WHERE address=?", (account.storage_key,))
            self._audit(db, "grant-" + role.name.lower(), account.storage_key, actor=actor.storage_key,
                        principal=self._lookup_identity(db, account)[2])
            revision = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            command = "blacklist" if operation == "unblock" else operation
            self._store_undo(db, actor, undo_scope, command, ["role", account.storage_key, principal, current, saved])
            if capture_revision:
                return current, revision
            return principal

    def _store_undo(self, db, actor, scope, command, payload):
        if not scope:
            return
        now = self.clock()
        revision = db.execute("SELECT max(rowid) FROM identity_audit").fetchone()[0]
        ttl = 900 if command in {"role", "globaladmin"} else 1800
        db.execute("DELETE FROM command_undo WHERE expires<=?", (now,))
        db.execute("INSERT INTO command_undo VALUES (?,?,?,?,?,?,?,?)",
                   (revision, actor.storage_key, self._lookup(db, actor)[0], scope, command,
                    json.dumps(payload), now, now + ttl))

    def latest_undo(self, actor, scope):
        with self.transaction() as db:
            return db.execute("""SELECT issued,command FROM command_undo
                WHERE actor=? AND principal=? AND scope=? AND expires>?
                AND revision=(SELECT max(rowid) FROM identity_audit)""",
                (actor.storage_key, self._lookup(db, actor)[0], scope, self.clock())).fetchone()

    def undo_command(self, actor, conversation, command):
        """Compare against the same authorization journal inside the writer transaction."""
        with self.transaction(write=True) as db:
            principal, role = self._lookup(db, actor)
            row = db.execute("""SELECT revision,payload FROM command_undo
                WHERE actor=? AND principal=? AND scope=? AND expires>? AND command=?
                AND revision=(SELECT max(rowid) FROM identity_audit)""",
                (actor.storage_key, principal, conversation.storage_key, self.clock(), command)).fetchone()
            if not row:
                return False
            revision, payload = row
            action, address, *data = json.loads(payload)
            if action in {"block", "mode"}:
                trusted = action == "mode" and data[1] and data[1] == self._trusted_room_revision(db, conversation)
                if (address != conversation.storage_key or role == Role.BLOCKED or
                        not (trusted or self._room_admin(db, actor, conversation, role)) or
                        db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?",
                                   (address, actor.storage_key)).fetchone()):
                    raise PermissionError
            elif role < Role.ADMIN or (action == "trust" or command == "globaladmin") and role != Role.OWNER:
                raise PermissionError
            if action == "mode":
                db.execute("UPDATE rooms SET mode=? WHERE address=?", (data[0], address))
            elif action == "block":
                db.execute("INSERT INTO account_room_blocks VALUES (?,?)" if data[1] else
                           "DELETE FROM account_room_blocks WHERE room=? AND address=?", (address, data[0]))
            elif action == "admission":
                if data[0] is None:
                    db.execute("DELETE FROM rooms WHERE address=?", (address,))
                else:
                    mode, trusted, members, blocks = data[0]
                    db.execute("INSERT INTO rooms VALUES (?,?)", (address, mode))
                    db.executemany("INSERT INTO account_members VALUES (?,?,?)",
                                   ((address, *member) for member in members))
                    db.executemany("INSERT INTO account_room_blocks VALUES (?,?)",
                                   ((address, *block) for block in blocks))
                    if trusted:
                        db.execute("INSERT INTO trusted_qq_rooms VALUES (?,?)", (address, str(uuid4())))
            elif action == "trust":
                if data[0]:
                    db.execute("INSERT INTO trusted_qq_rooms VALUES (?,?)", (address, str(uuid4())))
                else:
                    db.execute("DELETE FROM trusted_qq_rooms WHERE address=?", (address,))
            elif action == "moderators":
                db.executemany("UPDATE account_members SET moderator=1 WHERE room=? AND address=?",
                               ((room, address) for room in data[0]))
            elif action == "moderator":
                room, prior = data
                if prior is None:
                    db.execute("DELETE FROM account_members WHERE room=? AND address=?", (room, address))
                else:
                    db.execute("UPDATE account_members SET moderator=? WHERE room=? AND address=?", (prior, room, address))
            elif action == "role":
                target, previous, saved = data
                if previous >= Role.ADMIN and role != Role.OWNER:
                    raise PermissionError
                db.execute("UPDATE people SET role=? WHERE id=?", (previous, target))
                db.execute("DELETE FROM blocked_roles WHERE principal=?", (target,))
                if saved:
                    db.execute("INSERT INTO blocked_roles VALUES (?,?,?)", (target, *saved))
            else:
                raise ValueError("Unknown undo record")
            db.execute("DELETE FROM command_undo WHERE revision=?", (revision,))
            self._audit(db, "undo-" + action, address, actor=actor.storage_key, principal=principal)
            return True

    def authorization_revision(self):
        with self.transaction() as db:
            return db.execute("SELECT max(rowid) FROM identity_audit").fetchone()[0]

    def _binding_source_live(self, address, bot):
        if not bot:
            return True
        platform, instance, subject = json.loads(address)
        account = Account(ProviderId(platform, instance), subject)
        room = Conversation(account.provider, bot, ChatKind.PRIVATE, subject, subject)
        return self._native_permission(account, room) is True

    def _replacement(self, db, target, principal):
        """Check before issuing a targeted invitation and again inside its confirmation transaction."""
        _, role, previous = self._lookup_identity(db, target)
        if previous == principal:
            return None
        if self._platform_bindings(db, principal, target.provider.platform):
            raise PlatformAccountAlreadyLinked("Only one account per platform can be linked")
        if previous is not None:
            if role not in {Role.VISITOR, Role.MEMBER}:
                raise PermissionError("Protected account")
            count = db.execute("SELECT count(*) FROM identity_bindings WHERE principal_id=? AND revoked_at IS NULL",
                               (previous,)).fetchone()[0]
            if count != 1:
                raise PermissionError("Target has other active bindings")
        return previous

    def _retire_replaced(self, db, target, previous):
        # Never copy the target's prior grants, memory, reminders or preferences into the inviting account.
        db.execute("INSERT INTO identity_cleanup_outbox(principal_id,created_at) VALUES (?,?)",
                   (previous, self.clock()))
        db.execute("DELETE FROM account_members WHERE address=?", (target.storage_key,))
        db.execute("DELETE FROM invitations WHERE person=? OR issuer=?", (previous, previous))
        # Advance the journal before removing old rows. A reused revision could
        # otherwise make a stale role review appear current after replacement.
        self._audit(db, "binding-replaced", target.storage_key, actor=target.storage_key)
        db.execute("DELETE FROM command_undo WHERE principal=? OR instr(payload,?)>0", (previous, previous))
        db.execute("DELETE FROM identity_audit WHERE principal_id=?", (previous,))
        db.execute("DELETE FROM identity_bindings WHERE principal_id=?", (previous,))
        db.execute("DELETE FROM people WHERE principal_id=?", (previous,))

    def invite(self, actor, existing, target, *, context=None, ttl=300, native_bot=None):
        """Authorize an exact target. Give the secret only to the intended recipient."""
        if type(ttl) is not int or not 1 <= ttl <= 300:
            raise ValueError("Invalid binding timeout")
        with self.transaction(write=True) as db:
            issuer, authority = self._lookup(db, actor)
            principal, role, principal_id = self._lookup_identity(db, existing)
            if issuer is None or principal is None or authority < Role.VISITOR or role < Role.VISITOR or (
                    issuer != principal and authority != Role.OWNER):
                raise PermissionError("Binding authorization required")
            if not self._binding_source_live(actor.storage_key, native_bot):
                raise PermissionError("Binding source no longer admitted")
            previous = self._replacement(db, target, principal_id)
            if self._lookup(db, target)[0] is not None and (
                    previous is None or context is None or target.provider.platform != "bilibili"):
                raise ValueError("Target already has an identity")
            now = self.clock()
            db.execute("DELETE FROM invitations WHERE expires<=?", (now,))
            if context is not None:
                active = db.execute(
                    "SELECT address,issuer_address FROM invitations WHERE context=?", (context,)).fetchall()
                same = (target.storage_key, actor.storage_key)
                if (any(row[0] == same[0] or row[1] == same[1] for row in active if tuple(row) != same)
                        or (len(active) >= 8 and not any(tuple(row) == same for row in active))):
                    raise ValueError("Scoped binding challenge quota exhausted")
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM invitations WHERE address=? AND issuer_address=? AND context IS ?",
                       (target.storage_key, actor.storage_key, context))
            db.execute("""
                INSERT INTO invitations(digest,address,person,issuer,expires,issuer_address,context,issued_at,
                                        target_principal,native_bot)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (self._digest(token), target.storage_key, principal, issuer, now + ttl, actor.storage_key,
                  context, now, previous, native_bot))
            self._audit(db, "binding-issued", target.storage_key, actor=actor.storage_key,
                        principal=principal_id)
            return token

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def issue_platform_link(self, source, *, native_bot=None):
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, source)
            if principal is None or role == Role.BLOCKED or not self._binding_source_live(source.storage_key, native_bot):
                raise PermissionError("Binding requires an active account")
            token = secrets.token_urlsafe(32)
            now = self.clock()
            db.execute("DELETE FROM platform_link_codes WHERE expires<=? OR issuer_address=?",
                       (now, source.storage_key))
            db.execute("INSERT INTO platform_link_codes VALUES (?,?,?,?,?)",
                       (self._digest(token), source.storage_key, principal, now + 300, native_bot))
            return token

    def pending_principal_cleanup(self):
        with self.transaction() as db:
            return tuple(db.execute("SELECT principal_id, remaining FROM identity_cleanup_outbox "
                                    "ORDER BY created_at, principal_id").fetchall())

    def finish_principal_cleanup(self, principal, step):
        if step not in {1, 2, 4, 8}:
            raise ValueError("Invalid identity cleanup stage")
        with self.transaction(write=True) as db:
            db.execute("UPDATE identity_cleanup_outbox SET remaining=remaining & ~? WHERE principal_id=?",
                       (step, principal))
            db.execute("DELETE FROM identity_cleanup_outbox WHERE principal_id=? AND remaining=0", (principal,))

    def confirm_platform_link(self, target, token):
        with self.transaction(write=True) as db:
            digest = self._digest(token)
            row = db.execute("SELECT issuer_address,principal_id,expires,native_bot FROM platform_link_codes WHERE digest=?",
                             (digest,)).fetchone()
            if row is None:
                return self._confirm_exact_invitation(db, target, digest)
            if row[2] <= self.clock():
                raise PermissionError("Invalid or expired invitation")
            issuer_address, principal, _, native_bot = row
            platform, instance, subject = json.loads(issuer_address)
            issuer = Account(ProviderId(platform, instance), subject)
            _, issuer_role, current = self._lookup_identity(db, issuer)
            if (current != principal or issuer_role == Role.BLOCKED or target.provider.platform == platform
                    or not self._binding_source_live(issuer_address, native_bot)):
                raise PermissionError("Binding authorization denied")
            previous = self._replacement(db, target, principal)
            if previous is not None:
                self._retire_replaced(db, target, previous)
            if self._lookup(db, target)[0] != principal:
                self._bind(db, target.storage_key, principal, "platform-link-code", issuer=issuer_address)
            db.execute("DELETE FROM retired_accounts WHERE address=?", (target.storage_key,))
            db.execute("DELETE FROM platform_link_codes WHERE digest=?", (digest,))
            self._audit(db, "binding-confirmed", target.storage_key, actor=target.storage_key, principal=principal)
            return previous

    def confirm(self, authenticated_target, token):
        with self.transaction(write=True) as db:
            return self._confirm_exact_invitation(db, authenticated_target, self._digest(token))

    def scoped_invitation_peers(self, context):
        with self.transaction() as db:
            rows = db.execute("""
                SELECT code.address,code.issuer_address,code.native_bot FROM invitations code
                JOIN identity_bindings b ON b.address=code.issuer_address AND b.revoked_at IS NULL
                JOIN people p ON p.principal_id=b.principal_id
                WHERE code.context=? AND code.expires>? AND p.id=code.issuer
                    AND (p.role>=? OR (p.role=? AND code.native_bot IS NOT NULL AND code.person=code.issuer))
                ORDER BY code.expires, code.address LIMIT 8
            """, (context, self.clock(), Role.MEMBER, Role.VISITOR))
            return tuple(json.loads(address)[2] for address, issuer, bot in rows
                         if self._binding_source_live(issuer, bot))

    def cancel_scoped_invitation(self, issuer, target, context):
        with self.transaction(write=True) as db:
            return db.execute("""
                DELETE FROM invitations WHERE issuer_address=? AND address=? AND context=?
            """, (issuer.storage_key, target.storage_key, context)).rowcount == 1

    def confirm_scoped_invitation(self, target, digest, context, occurred, *, authorize, acknowledge=False):
        with self.transaction(write=True) as db:
            if not authorize():
                raise PermissionError("Scoped invitation authority changed")
            return self._confirm_exact_invitation(
                db, target, digest, context=context, occurred=occurred, acknowledge=acknowledge)

    def pending_binding_receipts(self, context):
        with self.transaction(write=True) as db:
            db.execute("DELETE FROM identity_binding_outbox WHERE expires<=?", (self.clock(),))
            return db.execute("""
                SELECT o.id, b.address FROM identity_binding_outbox o JOIN identity_bindings b USING(binding_id)
                WHERE o.context=? ORDER BY o.expires, o.id LIMIT 8
            """, (context,)).fetchall()

    def binding_receipt_allowed(self, ident, account, context):
        with self.transaction() as db:
            row = db.execute("""
                SELECT b.issued_by, o.native_bot FROM identity_binding_outbox o JOIN identity_bindings b USING(binding_id)
                JOIN people target_role ON b.principal_id=target_role.principal_id
                JOIN identity_bindings sender ON sender.address=b.issued_by AND sender.revoked_at IS NULL
                JOIN people sender_role ON sender.principal_id=sender_role.principal_id
                WHERE o.id=? AND o.context=? AND b.address=? AND o.expires>? AND b.revoked_at IS NULL
                    AND ((target_role.role>=? AND sender_role.role>=?) OR
                         (target_role.role=? AND o.native_bot IS NOT NULL AND sender.principal_id=b.principal_id))
                    AND (sender.principal_id=b.principal_id OR sender_role.role=?)
            """, (ident, context, account.storage_key, self.clock(), Role.MEMBER, Role.MEMBER, Role.VISITOR,
                  Role.OWNER)).fetchone()
            return row is not None and self._binding_source_live(*row)

    def finish_binding_receipt(self, ident):
        with self.transaction(write=True) as db:
            db.execute("DELETE FROM identity_binding_outbox WHERE id=?", (ident,))

    def _confirm_exact_invitation(self, db, authenticated_target, digest, *, context=None, occurred=None,
                                  acknowledge=False):
        row = db.execute("""SELECT address, person, issuer, expires, issuer_address, context, issued_at,
                                   target_principal,native_bot FROM invitations WHERE digest=?""", (digest,)).fetchone()
        now = self.clock()
        if (row is None or row[0] != authenticated_target.storage_key or row[3] <= now or row[5] != context
                or (context is not None and not (type(occurred) in {int, float}
                        and (row[6] if row[6] is not None else row[3] - 300) - 1 <= occurred <= now + 5))):
            raise PermissionError("Invalid or expired invitation")
        roles = dict(db.execute("SELECT id,role FROM people WHERE id IN (?,?)", (row[1], row[2])))
        if not self._binding_source_live(row[4], row[8]):
            raise PermissionError("Binding source no longer admitted")
        native = row[8] is not None and row[1] == row[2]
        minimum = Role.MEMBER if context is not None and not native else Role.VISITOR
        if roles.get(row[1], Role.BLOCKED) < minimum or roles.get(row[2], Role.BLOCKED) < minimum:
            raise PermissionError("Binding authorization revoked")
        if not db.execute("""SELECT 1 FROM identity_bindings b JOIN people p USING(principal_id)
            WHERE b.address=? AND p.id=? AND b.revoked_at IS NULL""", (row[4], row[2])).fetchone():
            raise PermissionError("Binding issuer account revoked")
        if row[1] != row[2] and roles[row[2]] != Role.OWNER:
            raise PermissionError("Binding authorization revoked")
        previous = self._replacement(db, authenticated_target, row[1])
        if previous != row[7]:
            raise PermissionError("Target identity changed after invitation")
        if previous is not None:
            if context is None or authenticated_target.provider.platform != "bilibili":
                raise PermissionError("Replacement requires a verified scoped proof")
            self._retire_replaced(db, authenticated_target, previous)
        binding = self._bind(db, row[0], row[1], "adapter-invitation", issuer=row[4])
        if acknowledge:
            db.execute("INSERT INTO identity_binding_outbox VALUES (?,?,?,?,?)",
                       (digest, context, binding, now + 120, row[8]))
        db.execute("DELETE FROM retired_accounts WHERE address=?", (row[0],))
        db.execute("DELETE FROM invitations WHERE address=?", (row[0],))
        self._audit(db, "binding-confirmed", row[0], actor=row[0],
                    principal=self._lookup_identity(db, authenticated_target)[2])
        return row[1]

    def unlink(self, actor, account, *, expected_principal=None):
        with self.transaction(write=True) as db:
            principal, target_role, principal_id = self._lookup_identity(db, account)
            issuer, authority = self._lookup(db, actor)
            if (principal is None or issuer is None or authority < Role.VISITOR
                    or (expected_principal is not None and principal_id != expected_principal)
                    or (issuer != principal and authority != Role.OWNER)):
                raise PermissionError("Unlink authorization required")
            if target_role == Role.OWNER:
                count = db.execute("""SELECT count(*) FROM identity_bindings JOIN people USING(principal_id)
                    WHERE role=? AND revoked_at IS NULL""", (Role.OWNER,)).fetchone()[0]
                if count <= 1:
                    raise PermissionError("Last owner account cannot be unlinked")
            self._revoke(db, account.storage_key, actor.storage_key)

    def _revoke(self, db, address, actor):
        principal = db.execute("SELECT principal_id FROM identity_bindings WHERE address=? AND revoked_at IS NULL",
                               (address,)).fetchone()
        db.execute("UPDATE identity_bindings SET revoked_at=?,revoked_by=? WHERE address=? AND revoked_at IS NULL",
                   (self.clock(), actor, address))
        db.execute("DELETE FROM account_members WHERE address=?", (address,))
        db.execute("INSERT OR IGNORE INTO retired_accounts VALUES (?)", (address,))
        db.execute("DELETE FROM invitations WHERE address=? OR issuer_address=?", (address, address))
        db.execute("""DELETE FROM identity_binding_outbox WHERE binding_id IN
                   (SELECT binding_id FROM identity_bindings WHERE address=? OR issued_by=?)""", (address, address))
        if principal:
            self._audit(db, "binding-revoked", address, actor=actor, principal=principal[0])

    def set_room(self, actor, room, mode, members=()):
        if room.kind is not ChatKind.GROUP or mode not in {None, "mention", "smart", "open"}:
            raise ValueError("Invalid group policy")
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, actor)
            if role != Role.OWNER:
                raise PermissionError("Owner authorization required")
            db.execute("DELETE FROM rooms WHERE address=?", (room.storage_key,))
            self._audit(db, "room-set", room.storage_key, actor=actor.storage_key, principal=principal)
            if mode is None:
                return
            db.execute("INSERT INTO rooms VALUES (?,?)", (room.storage_key, mode))
            for account in members:
                principal, role = self._lookup(db, account)
                if account.provider != room.provider or role < Role.MEMBER:
                    raise ValueError("Group member must be an authorized account on this provider")
                db.execute("INSERT OR IGNORE INTO account_members(room,address) VALUES (?,?)", (room.storage_key, account.storage_key))

    @staticmethod
    def _trusted_room_revision(db, room):
        if room.kind is not ChatKind.GROUP or room.provider.platform != "qq":
            return None
        row = db.execute("SELECT revision FROM trusted_qq_rooms WHERE address=?",
                         (room.storage_key,)).fetchone()
        return row[0] if row else None

    def change_room_mode(self, actor, room, mode, *, trust_revision=None, undo_scope=None):
        if room.kind is not ChatKind.GROUP or mode not in {"mention", "smart"}:
            raise ValueError("Invalid room mode")
        with self.transaction(write=True) as db:
            principal, role = self._lookup(db, actor)
            trusted = (trust_revision is not None and actor.provider == room.provider and role != Role.BLOCKED
                       and trust_revision == self._trusted_room_revision(db, room)
                       and not db.execute("SELECT 1 FROM account_room_blocks WHERE room=? AND address=?",
                                          (room.storage_key, actor.storage_key)).fetchone())
            if not principal or not (self._room_admin(db, actor, room, role) or trusted):
                raise PermissionError("Room administrator required")
            before = db.execute("SELECT mode FROM rooms WHERE address=?", (room.storage_key,)).fetchone()[0]
            if before == mode:
                return False
            db.execute("UPDATE rooms SET mode=? WHERE address=?", (mode, room.storage_key))
            self._audit(db, "room-mode-" + mode, room.storage_key, actor=actor.storage_key,
                        principal=self._lookup_identity(db, actor)[2])

            self._store_undo(db, actor, undo_scope, "groupmode", ["mode", room.storage_key, before, trust_revision])
            return True

    def change_room_member(self, actor, room, target, *, grant):
        if room.kind != ChatKind.GROUP or target.provider != room.provider:
            raise ValueError("Invalid group member")
        with self.transaction(write=True) as db:
            _, actor_role, principal = self._lookup_identity(db, actor)
            _, target_role = self._lookup(db, target)
            room_grant = db.execute("SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()
            if not room_grant or actor.provider != room.provider or (actor_role != Role.OWNER and (
                    not self._room_admin(db, actor, room, actor_role) or target_role >= Role.ADMIN
                    or self._room_admin(db, target, room, target_role))):
                raise PermissionError("Room membership modification denied")
            if grant:
                if target_role < Role.MEMBER:
                    raise PermissionError("Target has no verified member role")
                db.execute("INSERT OR IGNORE INTO account_members(room,address) VALUES (?,?)",
                           (room.storage_key, target.storage_key))
            else:
                db.execute("DELETE FROM account_members WHERE room=? AND address=?",
                           (room.storage_key, target.storage_key))
            self._audit(db, "room-grant" if grant else "room-revoke", target.storage_key,
                        actor=actor.storage_key, principal=principal)

    def change_room_admission(self, actor, room, *, grant, desktop_owner=False, undo_scope=None):
        if room.kind != ChatKind.GROUP or (actor.provider != room.provider and not desktop_owner):
            raise ValueError("Invalid room")
        with self.transaction(write=True) as db:
            _, role, principal = self._lookup_identity(db, actor)
            if role < (Role.OWNER if desktop_owner else Role.ADMIN):
                raise PermissionError("Global administrator authorization required")
            address = room.storage_key
            row = db.execute("SELECT mode FROM rooms WHERE address=?", (address,)).fetchone()
            if bool(row) == grant:
                return False
            if grant:
                snapshot = None
                db.execute("INSERT OR IGNORE INTO rooms VALUES (?,'mention')", (room.storage_key,))
                if actor.provider == room.provider:
                    db.execute("INSERT OR IGNORE INTO account_members(room,address) VALUES (?,?)",
                               (room.storage_key, actor.storage_key))
            else:
                snapshot = [row[0], bool(self._trusted_room_revision(db, room)),
                            db.execute("SELECT address,moderator FROM account_members WHERE room=?", (address,)).fetchall(),
                            db.execute("SELECT address FROM account_room_blocks WHERE room=?", (address,)).fetchall()]
                db.execute("DELETE FROM rooms WHERE address=?", (room.storage_key,))
            self._audit(db, "room-open" if grant else "room-close", room.storage_key,
                        actor=actor.storage_key, principal=principal)

            self._store_undo(db, actor, undo_scope, "whitelist", ["admission", address, snapshot])
            return True

    def room_whitelisted(self, address):
        """Check the exact provider, bot and group address, independently of trust."""
        with self.transaction() as db:
            return db.execute("SELECT 1 FROM rooms WHERE address=?", (address,)).fetchone() is not None

    def _moderation_candidates(self, actor, *, bot):
        """Internal input to native checks. Never project these identifiers without checking moderation."""
        with self.transaction() as db:
            _, role = self._lookup(db, actor)
            if role < Role.MEMBER:
                private = Conversation(actor.provider, bot, ChatKind.PRIVATE, actor.subject, actor.subject)
                if (role == Role.BLOCKED or not self._native_permission(actor, private)
                        or self._lookup(db, actor)[0] is None):
                    return []
            rooms = [json.loads(address) for (address,) in db.execute("""
                SELECT address FROM rooms WHERE NOT EXISTS (
                    SELECT 1 FROM account_room_blocks b WHERE b.room=rooms.address AND b.address=?
                ) ORDER BY address""", (actor.storage_key,))]
        return [room[4] for room in rooms if room[:3] == [actor.provider.platform, actor.provider.instance, bot]]

    def rooms_for_admin(self, actor, *, provider=None, bot=None):
        with self.transaction() as db:
            if self._lookup(db, actor)[1] < (Role.OWNER if provider else Role.ADMIN):
                raise PermissionError("Global administrator authorization required")
            address = provider or actor.provider
            rooms = [json.loads(address) for (address,) in db.execute("SELECT address FROM rooms ORDER BY address")]
        return [room[4] for room in rooms if room[:2] == [address.platform, address.instance]
                and (bot is None or room[2] == bot)]

    def trusted_rooms_for_owner(self, actor, *, bot):
        with self.transaction() as db:
            if actor.provider.platform != "qq" or self._lookup(db, actor)[1] != Role.OWNER:
                raise PermissionError("QQ owner authorization required")
            rooms = [json.loads(address) for (address,) in db.execute(
                "SELECT address FROM trusted_qq_rooms ORDER BY address")]
        return [room[4] for room in rooms if room[:3] == ["qq", actor.provider.instance, bot]]

    def trusted_room_status(self, actor, room):
        with self.transaction() as db:
            self._check_room_trust_owner(db, actor, room)
            admitted = db.execute("SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()
            return bool(admitted), self._trusted_room_revision(db, room), self._room_admission_revision(db, room)

    @staticmethod
    def _room_admission_revision(db, room):
        return db.execute("""SELECT MAX(rowid) FROM identity_audit WHERE target=?
                             AND action IN ('room-open','room-close','room-set','undo-admission')""",
                          (room.storage_key,)).fetchone()[0]

    def change_room_trust(self, actor, room, *, trusted, expected, undo_scope=None):
        with self.transaction(write=True) as db:
            principal = self._check_room_trust_owner(db, actor, room)
            current = self._trusted_room_revision(db, room)
            if (not db.execute("SELECT 1 FROM rooms WHERE address=?", (room.storage_key,)).fetchone()
                    or (current, self._room_admission_revision(db, room)) != expected
                    or bool(current) == trusted):
                raise PermissionError("Group admission or trust changed")
            if trusted:
                db.execute("INSERT INTO trusted_qq_rooms VALUES (?,?)", (room.storage_key, str(uuid4())))
            else:
                db.execute("DELETE FROM trusted_qq_rooms WHERE address=?", (room.storage_key,))
            self._audit(db, "room-trust" if trusted else "room-untrust", room.storage_key,
                        actor=actor.storage_key, principal=principal)

            self._store_undo(db, actor, undo_scope, "whitelist", ["trust", room.storage_key, not trusted])

    def _check_room_trust_owner(self, db, actor, room):
        _, role, principal = self._lookup_identity(db, actor)
        if (room.kind is not ChatKind.GROUP or room.provider.platform != "qq"
                or actor.provider != room.provider or role != Role.OWNER):
            raise PermissionError("QQ owner authorization required")
        return principal

    def access(self, account, room):
        return self.access_identity(account, room)[:3]

    def room_membership_signature(self, room):
        with self.transaction() as db:
            # Closing/reopening the same room must invalidate in-flight media and replies,
            # even if the exact same accounts are restored.
            epoch = self._room_admission_revision(db, room), self._trusted_room_revision(db, room)
            return epoch, tuple(db.execute("""SELECT m.address,b.binding_id,p.role,m.moderator
                FROM account_members m JOIN identity_bindings b USING(address)
                JOIN people p USING(principal_id)
                WHERE m.room=? AND b.revoked_at IS NULL AND p.role>=?
                AND NOT EXISTS (SELECT 1 FROM account_room_blocks x WHERE x.room=m.room AND x.address=m.address)
                ORDER BY m.address""",
                                    (room.storage_key, Role.MEMBER)))

    def access_identity(self, account, room):
        return self.conversation_permissions(account, room)[:4]

    def conversation_permissions(self, account, room):
        return self.conversation_policy(account, room)[:5]

    def conversation_policy(self, account, room):
        with self.transaction() as db:
            principal, role, principal_id = self._lookup_identity(db, account)
            if principal_id is None or account.provider != room.provider or role == Role.BLOCKED:
                return principal, role, None, principal_id, False, None
            if room.kind is ChatKind.PRIVATE:
                native = self._native_permission(account, room)
                if native:
                    role = max(role, Role.MEMBER)
                allowed = (role >= Role.MEMBER and account.subject == room.peer and native is not False)
                return principal, role, "open" if allowed else None, principal_id, False, None
            row = db.execute("""SELECT mode FROM rooms WHERE rooms.address=?
                              AND NOT EXISTS (SELECT 1 FROM account_room_blocks b
                                  WHERE b.room=rooms.address AND b.address=?)""",
                             (room.storage_key, account.storage_key)).fetchone()
            moderator = self._room_admin(db, account, room, role)
            if moderator and self._native_permission(account, room):
                role = max(role, Role.MEMBER)
            trusted = self._trusted_room_revision(db, room) if row else None
            return principal, role, row[0] if row else None, principal_id, moderator, trusted
