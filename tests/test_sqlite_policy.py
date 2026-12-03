from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fat_fish.core.sqlite_policy import managed_sqlite


class ManagedSQLiteTests(unittest.TestCase):
    def assert_mode(self, mode, expected):
        original = sqlite3.connect
        with TemporaryDirectory() as temporary, patch.dict(os.environ):
            if mode is None:
                os.environ.pop("FFA_CLAIM_DURABILITY", None)
            else:
                os.environ["FFA_CLAIM_DURABILITY"] = mode
            path = Path(temporary) / "business.db"
            with managed_sqlite():
                for connect in (sqlite3.connect, sqlite3.dbapi2.connect):
                    with closing(connect(path)) as db, db:
                        db.execute("CREATE TABLE IF NOT EXISTS business (value INTEGER)")
                        db.cursor().execute("PRAGMA synchronous=OFF")
                        db.execute("PRAGMA journal_mode=DELETE")
                        self.assertEqual(db.execute("PRAGMA synchronous").fetchone(), (expected,))
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                        if expected == 1:
                            db.cursor().execute("PRAGMA wal_autocheckpoint=128")
                            self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone(), (0,))
                        db.execute("INSERT INTO business VALUES (1)")
                        db.commit()
                        db.cursor().execute("ATTACH DATABASE ? AS auxiliary", (str(path.with_suffix(".aux")),))
                        db.execute('PRAGMA "auxiliary".synchronous=OFF')
                        self.assertEqual(db.execute("PRAGMA auxiliary.journal_mode").fetchone(), ("wal",))
                        self.assertEqual(db.execute("PRAGMA auxiliary.synchronous").fetchone(), (expected,))
                        db.execute("CREATE TABLE IF NOT EXISTS auxiliary.business (value INTEGER)")
                        db.execute("INSERT INTO auxiliary.business VALUES (1)")
                        db.commit()
                        db.execute("DETACH DATABASE auxiliary")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    self.assertEqual(reader.execute("SELECT count(*) FROM business").fetchone(), (2,))
                with closing(sqlite3.connect(":memory:")) as db, db:
                    db.execute("ATTACH DATABASE ? AS persistent", (str(path),))
                    self.assertEqual(db.execute("PRAGMA persistent.journal_mode").fetchone(), ("wal",))
                    self.assertEqual(db.execute("PRAGMA persistent.synchronous").fetchone(), (expected,))
            self.assertIs(sqlite3.connect, original)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires SQLite WAL-reset fix")
    def test_default_connections_use_normal(self):
        self.assert_mode(None, 1)

    def test_strict_connections_use_full(self):
        self.assert_mode("strict", 2)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires SQLite WAL-reset fix")
    def test_balanced_connections_use_normal(self):
        self.assert_mode("balanced", 1)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 51, 3), "requires SQLite WAL-reset fix")
    def test_background_checkpoint_recovers_after_reader_release(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {"FFA_CLAIM_DURABILITY": "balanced"}):
            path = Path(temporary) / "backlog.db"
            with patch("fat_fish.core.sqlite_policy._HARD_LIMIT", 32768), managed_sqlite():
                with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path)) as reader:
                    with writer:
                        writer.execute("CREATE TABLE business (value BLOB)")
                    reader.execute("BEGIN")
                    reader.execute("SELECT count(*) FROM business").fetchone()
                    with writer:
                        writer.execute("INSERT INTO business VALUES (zeroblob(65536))")
                    deadline = monotonic() + 10
                    checkpoint = writer.checkpoint_states["main"]
                    while checkpoint.backlog * checkpoint.page_size < 32768:
                        self.assertLess(monotonic(), deadline)
                        sleep(.05)
                    with self.assertRaises(sqlite3.OperationalError) as error:
                        writer.execute("INSERT INTO business VALUES (NULL)")
                    self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    self.assertEqual(reader.execute("SELECT count(*) FROM business").fetchone(), (0,))
                    reader.rollback()
                    deadline = monotonic() + 10
                    while checkpoint.backlog:
                        self.assertLess(monotonic(), deadline)
                        sleep(.05)
                    with writer:
                        writer.execute("INSERT INTO business VALUES (NULL)")
                    self.assertEqual(writer.execute("PRAGMA integrity_check").fetchone(), ("ok",))
