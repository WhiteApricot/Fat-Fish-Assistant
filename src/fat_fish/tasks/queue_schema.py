"""Version checks for the durable Bilibili queue, before any task writes."""

SCHEMA_VERSION = 1

RECOMMENDATION_SLOTS = """
    CREATE TABLE IF NOT EXISTS external_recommendation_day (
        recipient TEXT NOT NULL, local_day TEXT NOT NULL, token TEXT NOT NULL, reserved REAL NOT NULL,
        PRIMARY KEY(recipient, local_day, token)
    )
"""

SHARE_OPERATIONS = """
    CREATE TABLE IF NOT EXISTS external_share_operation (
        token TEXT PRIMARY KEY, channel TEXT NOT NULL, address TEXT NOT NULL,
        state TEXT NOT NULL, created REAL NOT NULL, receipt TEXT,
        digest TEXT, receipt_time INTEGER, mention_intent TEXT
    )
"""


def existing_queue_layout(db):
    slots = {row[1]: row[5] for row in db.execute("PRAGMA table_info(external_recommendation_day)")}
    shares = {row[1] for row in db.execute("PRAGMA table_info(external_share_operation)")}
    return slots, shares


def require_queue_layout(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in {0, SCHEMA_VERSION}:
        raise ValueError("Unsupported Bilibili task database version")
    if version == 0:
        slots, shares = existing_queue_layout(db)
        if ((slots and {key for key, rank in slots.items() if rank} != {"recipient", "local_day", "token"})
                or (shares and not {"digest", "receipt_time", "mention_intent"} <= shares)):
            raise ValueError("Older Bilibili task database requires explicit offline conversion")
    return version
