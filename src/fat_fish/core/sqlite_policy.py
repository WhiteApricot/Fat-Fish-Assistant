"""SQLite policy for the managed FFA process, including sqlite3-based adapters."""
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import parse_qs, urlsplit


logger = logging.getLogger(__name__)
_PRAGMA = re.compile(
    r'\s*pragma\s+(?P<schema>(?:"(?:[^"]|"")*"|\w+)\s*\.\s*)?'
    r"(journal_mode|synchronous|wal_autocheckpoint|wal_checkpoint)\s*(?:[=(]|$)", re.I,
)
_WRITE = re.compile(r"\s*(?:insert|update|delete|replace|create|drop|alter|vacuum|begin\s+(?:immediate|exclusive))\b", re.I)
_SOFT_LIMIT = 2**20
_HARD_LIMIT = 32 * 2**20


def durability():
    mode = os.environ.get("FFA_CLAIM_DURABILITY", "balanced")
    if mode not in {"strict", "balanced"}:
        raise ValueError("Invalid FFA SQLite durability mode")
    return mode


def _schema(name):
    return '"' + name.replace('"', '""') + '"'


@dataclass
class CheckpointState:
    anchor: sqlite3.Connection
    page_size: int
    due: float = 0
    backoff: float = 1
    backlog: int = 0


@contextmanager
def managed_sqlite():
    """Apply the selected policy before importing the AstrBot host."""
    mode = durability()
    balanced = mode == "balanced"
    if balanced and sqlite3.sqlite_version_info < (3, 51, 3):
        raise RuntimeError("Balanced SQLite requires SQLite 3.51.3 or later")
    original, original_dbapi = sqlite3.connect, sqlite3.dbapi2.connect
    databases = {}
    lifecycle_lock = Lock()
    stop = Event()

    def configure(db, filename, *, read_only=False, schema="main"):
        if not filename:
            return
        schema = _schema(schema)
        if not read_only and db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "wal":
            if db.execute(f"PRAGMA {schema}.journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("Could not enable WAL")
        db.execute(f"PRAGMA {schema}.synchronous=" + ("NORMAL" if balanced else "FULL"))
        if db.execute(f"PRAGMA {schema}.synchronous").fetchone() != (1 if balanced else 2,):
            raise sqlite3.OperationalError("Could not configure SQLite durability")
        if balanced:
            db.execute("PRAGMA wal_autocheckpoint=0")
        if os.environ.get("FFA_SQLITE_AUDIT") == "1":
            logger.warning(
                "SQLite connection %s schema=%s journal=%s synchronous=%s autocheckpoint=%s",
                Path(filename).name, schema,
                db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0],
                db.execute(f"PRAGMA {schema}.synchronous").fetchone()[0],
                db.execute("PRAGMA wal_autocheckpoint").fetchone()[0],
            )

    def register(filename):
        if not balanced or not filename or Path(filename).name == "ffa-communication.seen.db":
            return None
        # The graph rebuild closes and deletes its shadow directory during maintenance.
        if Path(filename).parent.name.startswith("livingmemory_graph_rebuild_"):
            return None
        with lifecycle_lock:
            if filename not in databases:
                anchor = original(filename, check_same_thread=False)
                try:
                    configure(anchor, filename)
                    databases[filename] = CheckpointState(anchor, anchor.execute("PRAGMA page_size").fetchone()[0])
                except BaseException:
                    anchor.close()
                    raise
            return databases[filename]

    def policy_sql(sql):
        match = _PRAGMA.match(sql.rstrip("; \r\n\t"))
        if not match:
            return sql
        setting = match.group(2).lower()
        if setting == "wal_checkpoint" and balanced and not re.search(r"\(\s*PASSIVE\s*\)", sql, re.I):
            # Return status without issuing an inline checkpoint.
            return "SELECT 1, -1, -1"
        if sql[match.end() - 1:match.end()] not in {"=", "("}:
            return sql
        if setting in {"synchronous", "journal_mode"} or (balanced and setting == "wal_autocheckpoint"):
            return "PRAGMA " + (match.group("schema") or "") + setting
        return sql

    def check_pressure(db, sql):
        if _WRITE.match(sql) and any(
            state.backlog * state.page_size >= _HARD_LIMIT for state in db.checkpoint_states.values()
        ):
            # Return a retryable lock condition; the coordinator never holds the
            # caller waiting for an external reader to release its snapshot.
            error = sqlite3.OperationalError("SQLite WAL backlog exceeds hard limit")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.sqlite_errorname = "SQLITE_BUSY"
            raise error

    class Cursor(sqlite3.Cursor):
        def execute(self, sql, parameters=()):
            return self.connection.apply_statement(super().execute, sql, parameters)

        def executemany(self, sql, parameters):
            check_pressure(self.connection, sql)
            return super().executemany(sql, parameters)

    def enforce(action, first, second, database, source):
        pragma = str(first).lower()
        if action == sqlite3.SQLITE_ATTACH or (
            action == sqlite3.SQLITE_PRAGMA and second is not None
            and (pragma in {"journal_mode", "synchronous"}
                 or (balanced and pragma == "wal_autocheckpoint"))
        ) or (
            action == sqlite3.SQLITE_PRAGMA and balanced and pragma == "wal_checkpoint"
            and str(second).lower() != "passive"
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect(database, *args, **kwargs):
        base = kwargs.pop("factory", sqlite3.Connection)

        class Connection(base):
            policy_enabled = False

            def cursor(self, factory=Cursor):
                return super().cursor(factory)

            def execute(self, sql, parameters=()):
                return self.apply_statement(super().execute, sql, parameters)

            def executemany(self, sql, parameters):
                check_pressure(self, sql)
                return super().executemany(sql, parameters)

            def apply_statement(self, execute, sql, parameters):
                if not self.policy_enabled:
                    return execute(sql, parameters)
                check_pressure(self, sql)
                command = sql.split(None, 1)[0].lower() if sql.strip() else ""
                if command == "detach":
                    result = execute(sql, parameters)
                    active = {row[1] for row in super().execute("PRAGMA database_list")}
                    self.checkpoint_states = {
                        schema: state for schema, state in self.checkpoint_states.items() if schema in active
                    }
                    return result
                if command not in {"attach", "vacuum"}:
                    return execute(policy_sql(sql), parameters)
                if self.in_transaction:
                    raise sqlite3.OperationalError("Attach or VACUUM requires no active transaction")
                prior = {row[1] for row in super().execute("PRAGMA database_list")}
                self.set_authorizer(None)
                self.policy_enabled = False
                try:
                    result = execute(sql, parameters)
                    if command == "attach":
                        for _, schema, filename in super().execute("PRAGMA database_list").fetchall():
                            if schema not in prior:
                                try:
                                    configure(self, filename, schema=schema)
                                    state = register(filename)
                                    if state is not None:
                                        self.checkpoint_states[schema] = state
                                except BaseException:
                                    super().execute(f"DETACH DATABASE {_schema(schema)}")
                                    raise
                    return result
                finally:
                    self.policy_enabled = True
                    self.set_authorizer(enforce)

        db = original(database, *args, factory=Connection, **kwargs)
        db.checkpoint_states = {}
        try:
            filename = db.execute("PRAGMA database_list").fetchone()[2]
            name = os.fsdecode(database)
            options = parse_qs(urlsplit(name).query) if name.startswith("file:") else {}
            read_only = options.get("mode") == ["ro"] or options.get("immutable") == ["1"]
            explicit_transaction = getattr(db, "autocommit", None) is False
            if explicit_transaction:
                db.autocommit = True
            configure(db, filename, read_only=read_only)
            if explicit_transaction:
                db.autocommit = False
            db.policy_enabled = True
            db.set_authorizer(enforce)
            if filename and not read_only:
                state = register(filename)
                if state is not None:
                    db.checkpoint_states["main"] = state
            return db
        except BaseException:
            db.close()
            raise

    def checkpoints():
        while not stop.wait(.25):
            with lifecycle_lock:
                snapshot = tuple(databases.items())
            for filename, state in snapshot:
                if monotonic() < state.due:
                    continue
                try:
                    busy, frames, copied = state.anchor.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    backlog = max(0, frames - copied)
                    stalled = busy or (backlog and backlog >= state.backlog)
                    state.backlog = backlog
                    state.backoff = min(15, state.backoff * 2) if stalled else 1
                    if backlog * state.page_size >= _SOFT_LIMIT and not stalled:
                        state.backoff = .25
                    if stalled:
                        logger.warning("SQLite checkpoint deferred for %s (%d frames)", Path(filename).name, backlog)
                except sqlite3.Error:
                    logger.warning("SQLite checkpoint failed for %s", Path(filename).name, exc_info=True)
                    state.backoff = min(15, state.backoff * 2)
                state.due = monotonic() + state.backoff

    worker = Thread(target=checkpoints, name="ffa-sqlite-checkpoint", daemon=True)
    if balanced:
        worker.start()
    sqlite3.connect = sqlite3.dbapi2.connect = connect
    # The Claim Ledger also runs independently of the managed host. Publish
    # the selected policy for components created during the host lifecycle.
    previous_mode = os.environ.get("FFA_CLAIM_DURABILITY")
    os.environ["FFA_CLAIM_DURABILITY"] = mode
    try:
        yield
    finally:
        if previous_mode is None:
            os.environ.pop("FFA_CLAIM_DURABILITY", None)
        else:
            os.environ["FFA_CLAIM_DURABILITY"] = previous_mode
        sqlite3.connect, sqlite3.dbapi2.connect = original, original_dbapi
        stop.set()
        if balanced:
            worker.join()
        for state in databases.values():
            state.anchor.close()
