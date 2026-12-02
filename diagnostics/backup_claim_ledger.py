"""Create an online Claim Ledger backup and verify a separate restored copy."""
import argparse
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
from time import monotonic


def backup(source, destination):
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if not destination.parent.is_dir():
        raise ValueError("Backup destination directory must exist")
    if destination.exists():
        raise FileExistsError(destination)

    def copy(origin, target):
        deadline = monotonic() + 120

        def check_deadline(status, remaining, total):
            if status != sqlite3.SQLITE_DONE and monotonic() >= deadline:
                raise TimeoutError("SQLite online backup exceeded 120 seconds")

        with closing(sqlite3.connect(origin.as_uri() + "?mode=ro", uri=True)) as reader:
            with closing(sqlite3.connect(target)) as writer:
                reader.backup(writer, pages=256, progress=check_deadline)

    def verify(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite integrity_check failed")
            db.execute("SELECT id, state, updated FROM delivery LIMIT 1").fetchall()

    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        snapshot = Path(staging) / "snapshot.sqlite"
        restored = Path(staging) / "restored.sqlite"
        copy(source, snapshot)
        verify(snapshot)
        copy(snapshot, restored)
        verify(restored)
        # Publish without replacing a backup created by a concurrent operator.
        if os.name == "nt":
            snapshot.rename(destination)
        else:
            destination.hardlink_to(snapshot)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    arguments = parser.parse_args()
    backup(arguments.source, arguments.destination)
    print("Backup and separate restored copy passed SQLite integrity_check")
