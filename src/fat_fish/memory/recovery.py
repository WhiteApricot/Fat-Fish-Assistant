"""Connect recovery to separately managed installation keys and watermarks."""

import json
import os
import uuid
from pathlib import Path

from fat_fish.memory.erasure import ErasureLedger, LedgerError, Watermark
from fat_fish.memory.repository import MemoryRepository


CONTROL_LOCATOR = "ffa-memory-controls.json"


def controls_directory(database: Path, explicit=None) -> Path:
    private = database.parent
    instance = private.parent.resolve()
    locator = private / CONTROL_LOCATOR
    if locator.is_file():
        try:
            payload = json.loads(locator.read_text(encoding="utf-8"))
            if payload["schema"] != 1 or not Path(payload["directory"]).is_absolute():
                raise ValueError("Invalid controls locator")
            bound = Path(payload["directory"]).resolve()
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise LedgerError("Cognitive memory controls locator is invalid") from exc
        if explicit and Path(explicit).resolve() != bound:
            raise LedgerError("Cognitive memory controls differ from the instance binding")
        controls = bound
    elif explicit:
        controls = Path(explicit).resolve()
    else:
        controls = instance.with_name(instance.name + "-memory-controls")
    if controls.is_relative_to(instance):
        raise LedgerError("Erasure controls must be outside the live instance")
    return controls


def bind_controls(private: Path, controls: Path, *, instance: Path):
    controls = controls.resolve(strict=True)
    if controls.is_relative_to(instance.resolve()):
        raise LedgerError("Erasure controls must be outside the restored instance")
    payload = {"schema": 1, "directory": str(controls)}
    _write_control(private / CONTROL_LOCATOR, json.dumps(payload, separators=(",", ":")).encode())


def acquire_file_lease(path):
    """Hold a process-scoped lease while any live authority can write the ledger."""
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    lease = os.fdopen(descriptor, "r+b")
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lease
    except OSError as exc:
        lease.close()
        raise LedgerError("A cognitive memory runtime already owns this installation") from exc


def initialize_controls(controls: Path, *, protect=None) -> Watermark:
    """Provision a new independently retained control directory, exclusively."""
    controls = controls.resolve()
    controls.mkdir(mode=0o700, parents=False, exist_ok=False)
    if protect is not None:
        protect(controls)
    installation, key_id = uuid.uuid4().hex, "initial"
    key = os.urandom(32)
    payload = {"installation": installation, "first_key": key_id, "keys": {key_id: key.hex()}}
    _write_control(controls / "keys.json", json.dumps(payload, separators=(",", ":")).encode())
    ledger = ErasureLedger(controls / "erasure.jsonl", installation, {key_id: key}, key_id)
    mark = ledger.create()
    _write_control(controls / "trusted.watermark", ledger.anchor_path.read_bytes())
    ledger._sync_parent()
    return mark


def _write_control(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def open_controlled_repository(database: Path, controls: Path):
    controls = controls.resolve(strict=True)
    if controls.is_relative_to(database.parent.parent.resolve()):
        raise LedgerError("Erasure controls must be outside the live instance")
    return _open(database, controls)


def read_repository_status(database: Path):
    if not database.is_file():
        return {"available": False, "healthy": False}
    import sqlite3
    from contextlib import closing

    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.25)) as db:
        db.execute("BEGIN")
        mark = db.execute("SELECT value FROM meta WHERE key='ledger_applied_seq'").fetchone()
        if mark is None:
            raise LedgerError("Cognitive memory database has no erasure checkpoint")
        active = db.execute("SELECT count(*) FROM item WHERE state='active'").fetchone()[0]
        jobs = dict(db.execute("SELECT status,count(*) FROM job GROUP BY status"))
    return {"available": True, "healthy": None, "last_applied_erasure": int(mark[0]),
            "active_items": active, "extraction_jobs": jobs}


def export_checkpoint(database: Path, destination: Path):
    controls = controls_directory(database)
    with acquire_file_lease(controls.with_name(controls.name + ".lock")):
        ledger, expected = _controls(controls)
        _, mark, _ = ledger.read(expected)
        watermark = ledger.anchor_path.read_bytes()
        if ledger.authenticate_watermark(watermark) != mark:
            raise LedgerError("Cognitive erasure checkpoint changed during export")
        _write_control(destination, watermark)
        return mark


def replay_snapshot(database: Path, controls: Path, snapshot_root: Path, *, trusted_checkpoint=None) -> Watermark:
    """Open a restored database only using independently retained controls.

    The control directory must be supplied by the deployment, never extracted
    from an instance snapshot. Its checkpoint is the deployment's minimum
    independently retained watermark.
    """
    controls = controls.resolve(strict=True)
    if controls.is_relative_to(snapshot_root.resolve()) or controls.is_relative_to(database.parent.parent.resolve()):
        raise LedgerError("Erasure controls must be outside the snapshot and restored instance")
    with acquire_file_lease(controls.with_name(controls.name + ".lock")):
        ledger, expected = _controls(controls)
        if trusted_checkpoint is not None:
            external = trusted_checkpoint.resolve(strict=True)
            if external.is_relative_to(snapshot_root.resolve()) or external.is_relative_to(controls):
                raise LedgerError("Recovery checkpoint must be retained independently")
            minimum = ledger.authenticate_watermark(external.read_bytes())
            ledger.read(minimum)
            if minimum.seq > expected.seq:
                expected = minimum
        return MemoryRepository(database, ledger).open(expected)


def _controls(controls):
    try:
        keys = json.loads((controls / "keys.json").read_text(encoding="utf-8"))
        independent = (controls / "trusted.watermark").read_bytes()
        metadata = json.loads(independent)
        mark = Watermark(metadata["installation"], metadata["seq"], metadata["tail_mac"])
        ledger = ErasureLedger(controls / "erasure.jsonl", keys["installation"],
                               {k: bytes.fromhex(v) for k, v in keys["keys"].items()}, keys["first_key"],
                               independent_checkpoint=controls / "trusted.watermark")
        actual = ledger.authenticate_watermark(independent)
        if actual != mark:
            raise LedgerError("Trusted erasure watermark is invalid")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise LedgerError("Erasure controls could not be loaded") from exc
    return ledger, mark


def _open(database, controls):
    ledger, mark = _controls(controls)
    repository = MemoryRepository(database, ledger)
    return repository, repository.open(mark)
