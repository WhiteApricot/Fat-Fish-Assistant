"""Retry only read-only SQLite queries on a fresh connection after transient locks."""

import sqlite3
import time


def read_snapshot(connect, query, parameters):
    for delay in (.05, .10, None):
        try:
            with connect() as db:
                return db.execute(query, parameters).fetchall()
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0)
            if delay is None or (code & 0xff) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            time.sleep(delay)
