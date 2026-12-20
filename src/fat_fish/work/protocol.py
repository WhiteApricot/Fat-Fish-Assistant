"""Bounded Work v1 control messages and artifact block framing."""
import json
import re
import unicodedata
from uuid import UUID, uuid4

PATH = "/work/v1/connect"
CONTROL_LIMIT = 65536
CHUNK_LIMIT = 262144
ARTIFACT_LIMIT = 268435456
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "expired", "interrupted"})
STATES = TERMINAL | {"queued", "running", "waiting_input", "waiting_approval",
                     "paused", "cancelling", "outcome_unknown"}
ACTIONS = frozenset({"device.status", "screen.list", "screen.capture", "file.list",
                     "file.find", "file.get", "file.stat", "file.put", "script.run", "agent.run",
                     "workspace.apply", "effect.play", "project.lookup", "agent.models"})
CAPABILITIES = ACTIONS | {"agent.sessions", "task.query.result", "settings.sync"}
# This is a list of boolean permission gates, never an action or config-file editor.
SETTING_KEYS = frozenset({
    "device.status", "screen.list", "screen.capture", "file.list", "file.find", "file.stat", "file.get",
    "file.put", "script.run", "project.lookup", "project.find", "project.get", "project.run", "project.remember",
    "project.list", "project.forget", "workspace.apply", "agent.run", "agent.models", "agent.sessions",
    "agent.codex", "agent.dsh", "agent.edit", "agent.computer_use", "effect.play", "effect.fireworks",
    "effect.hearts", "effect.popup", "effect.danmaku", "effect.floating",
})
SETTINGS_REVISION = re.compile("[0-9a-f]{32}")


def device_settings(frame):
    """Validate a complete settings report. Nothing outside this projection goes to the dashboard."""
    required = {"version", "type", "message_id", "connection_id", "revision", "features", "paused"}
    reply = {"reply_to", "accepted"}
    if (not isinstance(frame, dict) or set(frame) not in (required, required | reply)
            or frame["type"] != "device.settings" or type(frame["version"]) is not int or frame["version"] != 1):
        raise ValueError("Unexpected device settings fields")
    uuid_text(frame["message_id"])
    uuid_text(frame["connection_id"])
    if "reply_to" in frame:
        uuid_text(frame["reply_to"])
        if type(frame["accepted"]) is not bool:
            raise ValueError("Invalid acknowledgement")
    revision, features = frame["revision"], frame["features"]
    if (not isinstance(revision, str) or not SETTINGS_REVISION.fullmatch(revision)
            or type(frame["paused"]) is not bool or type(features) is not list or len(features) > 64):
        raise ValueError("Invalid settings header")
    seen = set()
    for item in features:
        if (type(item) is not dict or set(item) != {"key", "label", "group", "enabled", "available"}
                or not isinstance(item["key"], str) or item["key"] not in SETTING_KEYS or item["key"] in seen
                or type(item["enabled"]) is not bool or type(item["available"]) is not bool):
            raise ValueError("Invalid feature switch")
        seen.add(item["key"])
        for text in (item["label"], item["group"]):
            if (not isinstance(text, str) or not text.strip() or len(text) > 48
                    or any(unicodedata.category(ch).startswith("C") for ch in text)):
                raise ValueError("Invalid feature label")
    return {"revision": revision, "features": [item.copy() for item in features], "paused": frame["paused"]}


def uuid_text(value):
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError("Expected a canonical UUID")
    return value


def frame(kind, **fields):
    return {"version": 1, "type": kind, "message_id": str(uuid4()), **fields}


def encode(payload):
    value = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(value.encode("utf-8")) > CONTROL_LIMIT:
        raise ValueError("Control frame exceeds size limit")
    return value


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON member")
    return result


def _reject_constant(value):
    raise ValueError("Invalid JSON constant")


def decode(text):
    if len(text.encode("utf-8")) > CONTROL_LIMIT:
        raise ValueError("Control frame exceeds size limit")
    payload = json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    if (not isinstance(payload, dict) or type(payload.get("version")) is not int
            or payload["version"] != 1 or not isinstance(payload.get("type"), str)):
        raise ValueError("Invalid control frame")
    uuid_text(payload.get("message_id"))
    return payload


def block(data):
    if not 24 < len(data) <= 24 + CHUNK_LIMIT:
        raise ValueError("Invalid artifact block size")
    return str(UUID(bytes=data[:16])), int.from_bytes(data[16:24], "big"), data[24:]
