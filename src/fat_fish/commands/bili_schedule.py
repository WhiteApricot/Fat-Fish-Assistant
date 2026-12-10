"""Expand friendly Bilibili schedule input to the existing validated policy format."""

from datetime import datetime, time, timedelta, timezone
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def delivery_channel(value):
    if value not in {"here", "qq", "lark", "bili_dm", "bili_mention"}:
        raise ValueError("Unsupported delivery channel")
    return {"bili_dm": "bilibili_dm", "bili_mention": "bilibili_mention"}.get(value, value)


def _zone(value):
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def local_zone():
    if configured := os.getenv("TZ"):
        if zone := _zone(configured.removeprefix(":")):
            return zone
    try:
        from tzlocal import get_localzone

        if zone := get_localzone():
            return ZoneInfo(zone.key)
    except (ImportError, OSError, ValueError, ZoneInfoNotFoundError):
        pass
    local = datetime.now().astimezone().tzinfo
    if local == timezone.utc or (local is not None and local.tzname(None) in {"UTC", "GMT"}):
        return ZoneInfo("UTC")
    raise ValueError("Local timezone is unavailable")


def _is_time(value):
    return re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) is not None


def _expiry(value, zone, now):
    if value is None:
        return (datetime.fromtimestamp(now, timezone.utc) + timedelta(days=7)).isoformat()
    if days := re.fullmatch(r"([0-9]{1,3})(?:d|天)", value, re.I):
        return (datetime.fromtimestamp(now, timezone.utc) + timedelta(days=int(days[1]))).isoformat()
    if value.casefold() in {"permanent", "forever", "永久", "永久有效"}:
        return value
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        return value
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        parsed = datetime.combine(parsed.date(), time(23, 59, 59))
    local = parsed.replace(tzinfo=zone)
    if local.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != parsed:
        raise ValueError("Invalid local expiry time")
    return local.isoformat()


def expand_schedule(kind, args, now):
    """Expand the public schedule syntax to the validated policy inputs."""
    if not args or args[0] not in {"on", "at"}:
        return args
    action, *words = args
    options = {}
    positional = []
    for word in words:
        key, equals, value = word.partition("=")
        if equals and key in {"tz", "until"}:
            if key in options or not value:
                raise ValueError("Repeated or empty schedule option")
            options[key] = value
        else:
            positional.append(word)
    words = positional
    zone = _zone(options["tz"]) if "tz" in options else None
    if "tz" in options and zone is None:
        raise ValueError("Unknown timezone")
    if zone is None:
        zone = local_zone()

    expires = _expiry(options.get("until"), zone, now)

    if kind == "policy":
        if action == "at":
            at = words.pop(0) if words and _is_time(words[0]) else "21:00"
            scope = words.pop(0) if words and words[0] in {"summary", "highlight", "both"} else "summary"
            return (action, zone.key, at, expires, scope, *words)
        scope = words.pop(0) if words and words[0] in {"summary", "highlight", "both"} else "summary"
        return (action, zone.key, expires, scope, *words)

    if action == "at":
        if kind != "recommend" or not words or not _is_time(words[0]):
            raise ValueError("Specify a daily time")
        cadence = (words.pop(0),)
    elif words and _is_time(words[0]):
        if len(words) < 2 or not _is_time(words[1]):
            raise ValueError("Specify both ends of the daily window")
        cadence = tuple(words[:2])
        del words[:2]
    else:
        cadence = ("00:00", "24:00")

    prefix = (action, zone.key, *cadence, expires)
    if kind == "daily-recommendation":
        values = []
        for default in ("2", "3"):
            values.append(words.pop(0) if words and words[0].isascii() and words[0].isdecimal() else default)
        channel = delivery_channel(words.pop(0)) if words and not words[0].isdecimal() else "here"
        return (*prefix, *values, channel, *(words or ["1"]))
    if kind == "recommend" and words and not words[0].isdecimal():
        words[0] = delivery_channel(words[0])
    return (*prefix, *words)
