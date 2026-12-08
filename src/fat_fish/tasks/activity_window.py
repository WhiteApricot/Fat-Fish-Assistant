"""Local civil windows and stable daily exploration slots."""
from datetime import datetime, time, timedelta
from hashlib import sha256


def validate_window(starts, stops):
    start = time.fromisoformat(starts)
    if not (len(starts) == len(stops) == 5 and (stops == "24:00" or start < time.fromisoformat(stops))):
        raise ValueError("Invalid activity window")


def window(local, starts, stops):
    first = datetime.combine(local.date(), time.fromisoformat(starts), local.tzinfo)
    day = local.date() + timedelta(days=stops == "24:00")
    last = datetime.combine(day, time.min if stops == "24:00" else time.fromisoformat(stops), local.tzinfo)
    return first.timestamp(), last.timestamp()


def due_slot(account, local, starts, stops, quota, now):
    first, last = window(local, starts, stops)
    if not first <= now < last or last <= first:
        return None
    length = (last - first) / quota
    index = min(quota - 1, int((now - first) / length))
    start = first + index * length
    end = start + length
    value = int.from_bytes(sha256(f"{account}:{local.date()}:{index}".encode()).digest()[:8])
    # Leave the tail for the periodic scheduler to see the slot before expiry.
    due = start + value / 2**64 * max(0, length - min(60, length / 4))
    return (index, end) if now >= due else None
