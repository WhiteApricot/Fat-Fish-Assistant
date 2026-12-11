"""Explicit conversion of older scheduling and share data while the instance is stopped."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys


def convert_task_database(path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from fat_fish.tasks.queue_schema import (RECOMMENDATION_SLOTS, SCHEMA_VERSION,
                                                existing_queue_layout, require_queue_layout)
    finally:
        sys.path.pop(0)

    path = Path(path)
    if not path.is_file():
        return
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise ValueError("Unsupported Bilibili task database version")
        slots, shares = existing_queue_layout(db)
        if slots and {key for key, rank in slots.items() if rank} == {"recipient", "local_day"}:
            db.execute("ALTER TABLE external_recommendation_day RENAME TO external_recommendation_day_before_conversion")
            db.execute(RECOMMENDATION_SLOTS)
            db.execute("""
                INSERT INTO external_recommendation_day(recipient,local_day,token,reserved)
                SELECT recipient, local_day, token, reserved FROM external_recommendation_day_before_conversion
            """)
            db.execute("DROP TABLE external_recommendation_day_before_conversion")
        if shares:
            for name, sql_type in (("digest", "TEXT"), ("receipt_time", "INTEGER"), ("mention_intent", "TEXT")):
                if name not in shares:
                    db.execute(f"ALTER TABLE external_share_operation ADD COLUMN {name} {sql_type}")
        require_queue_layout(db)
