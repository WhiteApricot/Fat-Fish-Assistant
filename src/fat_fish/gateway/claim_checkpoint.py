"""Checkpoint scheduling for the balanced Claim Ledger."""

from contextlib import closing
import logging
from pathlib import Path
import sqlite3
from threading import Event, Thread
from time import monotonic


log = logging.getLogger(__name__)


class ClaimLedgerBusy(sqlite3.OperationalError):
    """The ledger cannot safely admit another transaction."""


def configure(connection, *, balanced):
    connection.execute("PRAGMA synchronous=" + ("NORMAL" if balanced else "FULL"))
    if balanced:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        if connection.execute("PRAGMA wal_autocheckpoint").fetchone() != (0,):
            raise sqlite3.OperationalError("Could not disable Claim Ledger auto-checkpoint")
    if connection.execute("PRAGMA synchronous").fetchone() != (1 if balanced else 2,):
        raise sqlite3.OperationalError("Could not configure Claim Ledger durability")


class ClaimCheckpoint:
    def __init__(self, path, *, soft=2**20, hard=32*2**20):
        self.path = path
        self.wal = Path(path + "-wal")
        self.soft = soft
        self.hard = hard
        self.stop = Event()
        self.wake = Event()
        self.worker = Thread(target=self._run, name="ffa-claim-checkpoint", daemon=True)
        self.last = None
        self.failures = 0
        self.commits = 0

    def size(self):
        try:
            return self.wal.stat().st_size
        except FileNotFoundError:
            return 0

    def close(self):
        self.stop.set()
        self.wake.set()
        self.worker.join()

    def checkpoint(self):
        with closing(sqlite3.connect(self.path, timeout=0)) as db:
            configure(db, balanced=True)
            return db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    def _run(self):
        delay = 1.0
        previous = None
        completed = -1
        while not self.stop.is_set():
            requested = self.wake.wait(delay)
            self.wake.clear()
            if self.stop.is_set():
                break
            pending = self.commits
            if pending == completed and not requested:
                continue
            started = monotonic()
            try:
                result = self.checkpoint()
                self.last = (result, self.size(), monotonic() - started)
            except (sqlite3.Error, OSError):
                self.failures += 1
                log.exception("Claim Ledger checkpoint failed")
                delay = min(delay * 2, 15)
            else:
                busy, frames, copied = result
                if not busy and frames == copied:
                    completed = pending
                if busy:
                    self.failures += 1
                stalled = busy or (frames > copied and copied == previous)
                if stalled:
                    log.warning("Claim Ledger checkpoint stalled: frames=%d copied=%d bytes=%d",
                                frames, copied, self.last[1])
                previous = copied
                delay = min(delay * 2, 15) if stalled else 1
            # A high-water signal must not bypass failure or starvation backoff.
            if delay > 1:
                self.stop.wait(delay)
