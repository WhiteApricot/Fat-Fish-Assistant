"""Persist open-ended authorizations in the existing finite timestamp fields."""
from datetime import datetime, timezone

PERMANENT_EXPIRY = datetime(9999, 1, 1, tzinfo=timezone.utc).timestamp()


def parse_expiry(value, now, *, max_days=None):
    if value.casefold() in {"permanent", "forever", "永久", "永久有效"}:
        return PERMANENT_EXPIRY
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("Authorization expiry requires a timezone")
    timestamp = at.timestamp()
    if not now < timestamp < PERMANENT_EXPIRY or (max_days is not None and timestamp > now + max_days * 86400):
        raise ValueError("Authorization expiry outside the allowed interval")
    return timestamp


def format_expiry(timestamp, zone=timezone.utc):
    return "永久有效" if timestamp == PERMANENT_EXPIRY else datetime.fromtimestamp(timestamp, zone).isoformat()
