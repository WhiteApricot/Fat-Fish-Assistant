"""Project a private owner's facts as editable LivingMemory profile records."""
import asyncio
from datetime import datetime
import secrets

from .native_page import wait_committed
from .page_queries import publications

_SCOPE = "我的私聊"
_FIELDS = {"preferences": "个人偏好", "task_preferences": "任务偏好"}
_SECTIONS = {"basic", "status", *_FIELDS}


def _valid_key(key):
    return (isinstance(key, str) and 0 < len(key) <= 80 and key.strip() == key
            and key not in {"__proto__", "prototype", "constructor"}
            and not any(c in key for c in "：\r\n"))


def _fields(text):
    profile = {section: {} for section in _SECTIONS}
    lines = text.split("\n")
    while len(lines) > 1:
        prefix, _, rest = lines[-1].partition("：")
        key, _, value = rest.partition("：")
        section = next((k for k, label in _FIELDS.items() if prefix == label), None)
        if not section or not _valid_key(key) or not value or key in profile[section]:
            break
        profile[section] = {key: value, **profile[section]}
        lines.pop()
    profile["basic"]["事实"] = "\n".join(lines)
    return profile


def _text(profile):
    if (not isinstance(profile, dict) or set(profile) - _SECTIONS
            or not all(isinstance(content, dict) for content in profile.values())
            or set(profile.get("basic", {})) != {"事实"} or profile.get("status")):
        raise ValueError
    fact = profile["basic"]["事实"]
    if not isinstance(fact, str) or not fact.strip():
        raise ValueError
    lines = [fact.strip()]
    for section, label in _FIELDS.items():
        for key, value in profile.get(section, {}).items():
            if (not _valid_key(key) or not isinstance(value, str) or not value.strip()
                    or "\n" in value or "\r" in value):
                raise ValueError
            lines.append(f"{label}：{key}：{value.strip()}")
    return "\n".join(lines)


def _records(session):
    rows = publications(session.runtime, session.scope)
    return [r for r in rows if r["kind"] in {"chat", "explicit_fact"} and "card" not in r]


def _stamp(row):
    return row["id"], row["operation"], row["revision"]


def _record(ident, row):
    updated = datetime.fromtimestamp(row["occurred"]).strftime("%Y-%m-%d %H:%M") if row["occurred"] else "--"
    return dict(id=ident, scope=_SCOPE, persona_id=" ".join(row["text"].split())[:36],
                updated_at=updated, version=row["revision"] + 1, pending=[], pending_count=0,
                profile=_fields(row["text"]))


async def native_profiles(page, path, session, data, params):
    if session.scope.kind != "private" or not session.reference:
        raise PermissionError
    if path == "profiles/pending":
        return dict(pending=[])
    if path not in {"profiles", "profiles/detail", "profiles/history", "profiles/update", "profiles/delete"}:
        raise NotImplementedError
    rows = await asyncio.to_thread(_records, session)
    # Native POSTs carry only an id. Bind that handle to the exact publication
    # seen in this authenticated session, never to the row's list position.
    handles = session.seen.setdefault("profiles", {})
    if path == "profiles":
        reverse = {stamp: ident for ident, stamp in handles.items()}
        items = []
        for row in rows:
            stamp = _stamp(row)
            ident = reverse.get(stamp) or secrets.token_hex(16)
            record = _record(ident, row)
            if all(not data.get(k) or data[k] == record[k] for k in ("scope", "persona_id")):
                handles[ident] = stamp
                items.append(record)
        return dict(profiles=items, total=len(items))
    ident = data.get("id")
    if not isinstance(ident, str) or ident not in handles:
        raise LookupError
    row = next((r for r in rows if _stamp(r) == handles[ident]), None)
    if row is None:
        raise LookupError
    record = _record(ident, row)
    if path == "profiles/detail":
        # Another tab opening the same record must not inherit later saves.
        if ("profile", ident) in session.seen:
            ident = secrets.token_hex(16)
            handles[ident] = _stamp(row)
            record["id"] = ident
        session.seen["profile", ident] = _stamp(row)
        return dict(profile=record)
    if path == "profiles/history":
        # Superseded publications lose authorization; never recover their bodies.
        return dict(history=[dict(version=record["version"], created_at=record["updated_at"],
                                  source=_SCOPE, profile=record["profile"])])
    if session.seen.get(("profile", ident)) != _stamp(row):
        raise LookupError
    if path == "profiles/delete":
        target = dict(targets=[row])
        preview = await page._execute("memories/batch-delete", session, target, {})
        result = await page._execute("memories/batch-delete", session,
                                     dict(target, confirmation=preview["confirmation"]), {})
        handles.pop(ident, None)
        session.seen.pop(("profile", ident), None)
        return dict(deleted=result["count"] == 1)

    text = _text(data.get("profile"))
    if text == row["text"]:
        return dict(profile=record)
    result = await page._execute("memories/update", session, dict(row, text=text), {})
    await wait_committed(session, result["operation"])
    current = await asyncio.to_thread(_records, session)
    updated = next((r for r in current if r["operation"] == result["operation"]), None)
    if updated is None or updated["text"] != text:
        raise LookupError
    handles[ident] = session.seen["profile", ident] = _stamp(updated)
    return dict(profile=_record(ident, updated))
