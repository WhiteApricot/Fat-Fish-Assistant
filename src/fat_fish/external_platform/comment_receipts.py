"""Match a native public comment against the account, intent, and time that were recorded."""

import math


def comment_matches(row, intent, reply, account, submitted_at, now):
    return (isinstance(row, dict) and type(row.get("type")) is int and row["type"] == intent.comment_type
            and row.get("oid") == intent.oid and row.get("reply") == reply and row.get("root") == (intent.root or "0")
            and row.get("parent") == (intent.parent or "0") and row.get("author") == account
            and row.get("body") == intent.body and type(row.get("visibility")) is int and row["visibility"] == 0
            and type(row.get("created")) is int and math.floor(submitted_at) <= row["created"] <= math.floor(now))
