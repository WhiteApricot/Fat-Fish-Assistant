"""Bounded, locally stored artifacts and resumable protocol byte transfers."""

from contextlib import closing, contextmanager
import hashlib
import mimetypes
import os
from pathlib import Path
import sqlite3
import stat
import struct
from threading import RLock
import time
from uuid import UUID, uuid4

from .policy import WorkError

MAX_FILE = 256 * 1024 * 1024
MAX_STORE = 1024 * 1024 * 1024
BLOCK = 256 * 1024
CONFIRMED_TTL = 48 * 60 * 60


def valid_id(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (AttributeError, TypeError, ValueError):
        pass
    raise WorkError("invalid_argument", "expected UUID")


def filename(value):
    if not isinstance(value, str) or not value or value in {".", ".."} or len(value) > 255 or (
        value.endswith((" ", ".")) or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value)
    ):
        raise WorkError("invalid_argument", "invalid filename")
    from pathlib import PureWindowsPath
    if PureWindowsPath(value).is_reserved():
        raise WorkError("invalid_argument", "reserved filename")
    return value


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def binary_frame(transfer, offset, data):
    return UUID(transfer).bytes + struct.pack(">Q", offset) + data


class Artifacts:
    def __init__(self, root):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.inbound = {}
        self.lock = RLock()
        self.outgoing_reserved = 0
        self.receipts = root / "confirmed.sqlite3"
        with self._receipts() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS confirmed (
                artifact_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, size INTEGER NOT NULL,
                digest TEXT NOT NULL, mtime_ns INTEGER NOT NULL, confirmed_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS report_ack (
                artifact_id TEXT PRIMARY KEY, task_id TEXT, digest TEXT, confirmed_at REAL)""")
        self._prune()

    @contextmanager
    def _receipts(self):
        with closing(sqlite3.connect(self.receipts, timeout=5)) as db, db:
            yield db

    def inspect_outgoing(self, artifact):
        path = self.path(artifact["artifact_id"])
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size != artifact["size"] or sha256(path) != artifact["sha256"]):
            raise WorkError("artifact_invalid")
        latest = path.lstat()
        if (info.st_ino, info.st_size, info.st_mtime_ns) != (latest.st_ino, latest.st_size, latest.st_mtime_ns):
            raise WorkError("artifact_conflict")
        return info.st_ino, info.st_mtime_ns

    def confirm(self, task, artifact, ack, transfer, identity):
        artifact_id = valid_id(artifact["artifact_id"])
        if (ack.get("task_id") != valid_id(task) or ack.get("transfer_id") != valid_id(transfer)
                or ack.get("artifact_id") != artifact_id or ack.get("state") != "ready"
                or type(ack.get("offset")) is not int or ack["offset"] != artifact["size"]):
            raise WorkError("invalid_artifact_receipt")
        with self.lock, self._receipts() as db:
            path = self.path(artifact_id)
            if not path.exists():
                return
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_size != artifact["size"] or (info.st_ino, info.st_mtime_ns) != identity):
                raise WorkError("artifact_conflict")
            db.execute("INSERT OR IGNORE INTO confirmed VALUES (?,?,?,?,?,?)",
                       (artifact_id, task, info.st_size, artifact["sha256"], info.st_mtime_ns, time.time()))

            if artifact.get("filename") == "agent-reply.md":
                db.execute("INSERT OR IGNORE INTO report_ack VALUES (?,?,?,?)",
                           (artifact_id, task, artifact["sha256"], time.time()))

    def _prune(self, need=0):
        active = {entry["artifact_id"] for entry in self.inbound.values()}
        with self._receipts() as db:
            receipts = db.execute(
                "SELECT artifact_id,size,digest,mtime_ns,confirmed_at FROM confirmed ORDER BY confirmed_at"
            ).fetchall()
            for key, size, digest, mtime, when in receipts:
                if key in active:
                    continue
                path = self.path(key)
                try:
                    info = path.lstat()
                    eligible = (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                and (info.st_size, info.st_mtime_ns) == (size, mtime))
                    if not eligible or (need <= 0 and time.time() - when < CONFIRMED_TTL):
                        continue
                    if sha256(path) != digest:
                        continue
                    latest = path.lstat()
                    if (info.st_ino, info.st_size, info.st_mtime_ns) != (
                            latest.st_ino, latest.st_size, latest.st_mtime_ns):
                        continue
                    path.unlink()
                except FileNotFoundError:
                    size = 0
                except OSError:
                    continue
                need -= size
                db.execute("DELETE FROM confirmed WHERE artifact_id=?", (key,))

    def _room(self, size):
        if type(size) is not int or not 0 <= size <= MAX_FILE:
            raise WorkError("artifact_too_large")
        current = sum(p.stat().st_size for p in self.root.iterdir() if p.suffix in {".bin", ".part"})
        reserved = self.outgoing_reserved + sum(entry["size"] - entry["offset"] for entry in self.inbound.values())
        excess = current + reserved + size - MAX_STORE
        if excess > 0:
            self._prune(excess)
            current = sum(p.stat().st_size for p in self.root.iterdir() if p.suffix in {".bin", ".part"})
        if current + reserved + size > MAX_STORE:
            raise WorkError("artifact_quota")

    def publish(self, source, name=None):
        name = filename(name if name is not None else source.name)
        with source.open("rb") as stream:
            return self.publish_stream(stream, name, os.fstat(stream.fileno()).st_size)

    def publish_stream(self, stream, name, expected_size):
        name = filename(name)
        if len(name) > 180:
            stream.close()
            raise WorkError("filename_too_long")
        key = str(uuid4())
        target = self.root / (key + ".bin")
        temporary = self.root / (key + ".publish")
        with stream:
            with self.lock:
                self._room(expected_size)
                self.outgoing_reserved += expected_size
            digest = hashlib.sha256()
            size = 0
            published = False
            try:
                with temporary.open("xb") as out:
                    while data := stream.read(BLOCK):
                        size += len(data)
                        if size > expected_size:
                            raise WorkError("target_changed")
                        digest.update(data)
                        out.write(data)
                    if size != expected_size:
                        raise WorkError("target_changed")
                    out.flush()
                    os.fsync(out.fileno())
                with self.lock:
                    temporary.rename(target)
                    self.outgoing_reserved -= expected_size
                    published = True
            finally:
                if not published:
                    with self.lock:
                        self.outgoing_reserved -= expected_size
                        temporary.unlink(missing_ok=True)
        return dict(artifact_id=key, filename=name, size=size, sha256=digest.hexdigest(),
                    content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")

    def path(self, key):
        return self.root / (valid_id(key) + ".bin")

    def offer(self, msg):
        with self.lock:
            return self._offer(msg)

    def _offer(self, msg):
        key = valid_id(msg["transfer_id"])
        artifact = valid_id(msg["artifact_id"])
        old = self.inbound.get(key)
        if old is not None:
            for name in ("task_id", "artifact_id", "size", "sha256"):
                if old[name] != msg[name]:
                    raise WorkError("artifact_conflict")
            return old
        self._room(msg["size"])
        digest = msg.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WorkError("invalid_argument")
        path = self.root / (key + ".part")
        with path.open("wb"):
            pass
        entry = {k: msg[k] for k in ("task_id", "transfer_id", "artifact_id", "size", "sha256")}
        entry.update(path=path, offset=0, state="receiving")
        self.inbound[key] = entry
        return entry

    def chunk(self, frame):
        with self.lock:
            return self._chunk(frame)

    def _chunk(self, frame):
        if not 24 < len(frame) <= 24 + BLOCK:
            raise WorkError("invalid_argument")
        key = str(UUID(bytes=frame[:16]))
        entry = self.inbound.get(key)
        if entry is None or entry["state"] != "receiving":
            raise WorkError("artifact_missing")
        offset = struct.unpack(">Q", frame[16:24])[0]
        data = frame[24:]
        if offset + len(data) > entry["size"] or offset > entry["offset"]:
            raise WorkError("artifact_offset")
        with entry["path"].open("r+b") as stream:
            stream.seek(offset)
            if offset < entry["offset"]:
                if offset + len(data) > entry["offset"] or stream.read(len(data)) != data:
                    raise WorkError("artifact_conflict")
                return entry
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        entry["offset"] += len(data)
        return entry

    def commit(self, msg):
        with self.lock:
            return self._commit(msg)

    def _commit(self, msg):
        entry = self.inbound.get(valid_id(msg["transfer_id"]))
        if entry is None or any(entry[k] != msg.get(k) for k in ("task_id", "artifact_id")):
            raise WorkError("artifact_missing")
        if entry["state"] == "ready":
            return entry
        if entry["offset"] != entry["size"] or sha256(entry["path"]) != entry["sha256"]:
            raise WorkError("artifact_invalid")
        destination = self.path(entry["artifact_id"])
        if destination.exists():
            raise WorkError("artifact_conflict")
        entry["path"].rename(destination)
        entry["state"] = "ready"
        return entry

    def release(self, task):
        with self.lock:
            for transfer in [key for key, entry in self.inbound.items() if entry["task_id"] == task]:
                entry = self.inbound.pop(transfer)
                entry["path"].unlink(missing_ok=True)
                if entry["state"] == "ready":
                    self.path(entry["artifact_id"]).unlink(missing_ok=True)
