"""Local DSH desktop settings transport. FFA remains the only policy writer."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fat_fish.external_platform.authorization_expiry import PERMANENT_EXPIRY


_MAX_BYTES = 4 * 1024 * 1024
_REQUEST = re.compile(r"[a-f0-9]{32}")
_SECTIONS = {
    "xhs": {"status": (0, 0), "enable": (0, 0), "disable": (0, 0), "interaction": (1, 1),
            "quota": (2, 2), "auto": (2, 2), "confirm": (1, 1), "cancel": (1, 1),
            "explore": (1, 1), "budget": (1, 1), "schedule": (1, 1)},
    "interaction": {"status": (0, 0), "on": (0, 0), "off": (0, 0), "restricted": (0, 0), "full": (0, 0)},
    "mine": {"status": (0, 0), "on": (0, 0), "off": (0, 0), "add": (1, 1), "remove": (1, 1)},
    "bot": {"status": (0, 0), "on": (0, 0), "off": (0, 0), "add": (1, 1), "remove": (1, 1),
            "learn-on": (0, 0), "learn-off": (0, 0)},
    "memory": {"status": (0, 0), "on": (0, 0), "off": (0, 0), "search": (1, 1),
               "cards": (1, 1), "update": (2, 2)},
    "group": {"trust-review": (3, 3), "trust-confirm": (3, 3), "trust-cancel": (3, 3),
              "mode": (3, 3), "cooldown": (3, 3), "web": (3, 3), "sources": (3, 3), "commands": (3, 3),
              "persona-add": (3, 3), "persona-edit": (4, 4), "persona-remove": (3, 3),
              "block-add": (3, 3), "block-remove": (3, 3), "memory": (3, 3),
              "memory-search": (3, 3), "memory-update": (4, 4), "memory-remember": (3, 3),
              "memory-delete-review": (3, 3), "memory-delete-confirm": (3, 3), "memory-delete-cancel": (3, 3),
              "memory-reset-review": (3, 3), "memory-reset-confirm": (3, 3), "memory-reset-cancel": (3, 3),
              "moderator-review": (3, 3), "moderator-confirm": (3, 3),
              "moderator-cancel": (3, 3), "moderator-remove": (3, 3)},
    "task": {"cancel": (1, 1)},
    "platform-access": {"add": (3, 3), "remove": (3, 3)},
    "chat": {"work-feature": (3, 3), "work-start": (0, 0), "work-stop": (0, 0), "work-restart": (0, 0), "effects-on": (0, 1), "effects-off": (0, 1),
             "web-on": (0, 0), "web-off": (0, 0), "commands-on": (0, 0), "commands-off": (0, 0),
             "owner-commands-on": (0, 0), "owner-commands-off": (0, 0),
             "owner-web-on": (0, 0), "owner-web-off": (0, 0),
             "owner-sources-on": (0, 0), "owner-sources-off": (0, 0), "personal": (1, 1),
             "persona": (1, 1), "persona-reset": (0, 0),
             "persona-add": (1, 1), "persona-edit": (2, 2), "persona-remove": (1, 1),
             "private-persona-add": (1, 1), "private-persona-edit": (2, 2), "private-persona-remove": (1, 1)},
    "schedule": {"status": (0, 0), "off": (0, 0), "on": (4, 6)},
    "daily-recommendation": {"status": (0, 0), "off": (0, 0), "on": (8, 8)},
    "owner-exploration": {"status": (0, 0), "off": (0, 0), "on": (4, 6)},
    "reply-policy": {"save": (1, 32)},
    "recommend": {"status": (0, 0), "off": (0, 0), "at": (3, 5), "on": (4, 6)},
    "policy": {"status": (0, 0), "off": (0, 0), "at": (5, 6), "on": (6, 6)},
}


@dataclass(frozen=True)
class SettingsRequest:
    request_id: str
    section: str
    command: tuple[str, ...]
    action: str = ""

    @classmethod
    def parse(cls, body):
        if type(body) is not dict or set(body) != {"id", "section", "action", "values", "created_at"}:
            raise ValueError("Invalid desktop settings request")
        ident, section, action, values = (body[key] for key in ("id", "section", "action", "values"))
        if not all(isinstance(item, str) for item in (ident, section, action)):
            raise ValueError("Invalid desktop settings selectors")
        created = body["created_at"]
        if type(created) not in {int, float} or not -5 <= time.time() - created <= 30:
            raise ValueError("Desktop settings request expired")
        allowed = _SECTIONS.get(section, {}).get(action)
        if (not _REQUEST.fullmatch(ident) or allowed is None or type(values) is not list
                or not allowed[0] <= len(values) <= allowed[1]):
            raise ValueError("Desktop settings change is outside the supported scope")
        operation = action.removeprefix("private-")
        for index, value in enumerate(values):
            text = index == len(values)-1 and operation in {"persona", "persona-add", "persona-edit"}
            if (not isinstance(value, str) or not value.strip()
                    or (len(value.encode("utf8")) > _MAX_BYTES if text else len(value) > 150)
                    or any(ord(c) < 32 and not (text and c in "\n\r\t") for c in value)):
                raise ValueError("Invalid settings value")
        values = [value.strip() for value in values]
        if operation in {"persona-edit", "persona-remove"} and not re.fullmatch(
                r"[1-9][0-9]*", values[2 if section == "group" else 0]):
            raise ValueError("Invalid persona row")
        expiry = {("schedule", "on"): 3, ("owner-exploration", "on"): 3,
                  ("daily-recommendation", "on"): 3, ("recommend", "at"): 2, ("recommend", "on"): 3,
                  ("policy", "at"): 2, ("policy", "on"): 1}.get((section, action))
        if expiry is not None and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", values[expiry]):
            try:
                local = datetime.fromisoformat(values[expiry])
                selected = local.replace(tzinfo=ZoneInfo(values[0]))
                if selected.astimezone(timezone.utc).astimezone(selected.tzinfo).replace(tzinfo=None) != local:
                    raise ValueError("Nonexistent local time")
                values[expiry] = selected.isoformat()
            except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
                raise ValueError("Invalid local authorization time") from exc
        if expiry is not None:
            zone, *positionals = values
            until = positionals.pop(expiry - 1)
            channel_position = {"daily-recommendation": 4, "recommend": 1 if action == "at" else 2}.get(section)
            if channel_position is not None and channel_position < len(positionals):
                channel = positionals[channel_position]
                positionals[channel_position] = {
                    "bilibili_dm": "bili_dm", "bilibili_mention": "bili_mention",
                }.get(channel, channel)
            values = [*positionals, f"tz={zone}", f"until={until}"]
        if section == "group":
            value = values[2]
            if (action == "mode" and value not in {"mention", "smart"}
                    or action == "cooldown" and (not value.isdecimal() or not 30 <= int(value) <= 1800)
                    or action == "memory" and value not in {"on", "off", "status"}
                    or action in {"memory-delete-review", "memory-update"} and not re.fullmatch("[0-9a-f]{24}", value)
                    or action == "memory-reset-review" and value != "reset"
                    or action.endswith(("-confirm", "-cancel")) and not _REQUEST.fullmatch(value)
                    or action in {"web", "commands", "sources", "trust-review"} and value not in {"on", "off"}):
                raise ValueError("Invalid group preference")
        if section == "task":
            from fat_fish.work.protocol import uuid_text
            uuid_text(values[0])
        if section == "xhs":
            command = _xhs_command(action, values)
        elif section == "chat":
            if action == "work-feature":
                from fat_fish.work.protocol import SETTING_KEYS, SETTINGS_REVISION
                target, state, revision = values
                if target not in SETTING_KEYS or state not in {"on", "off"} or not SETTINGS_REVISION.fullmatch(revision):
                    raise ValueError("Invalid Work feature change")
                command = ("work", "feature", target, state, revision)
            elif action in {"work-start", "work-stop", "work-restart"}:
                command = ("work", action.split("-")[1])
            elif action in {"effects-on", "effects-off"}:
                from fat_fish.work import effects
                if values and effects.switch_name(values[0]) not in effects.EFFECT_SWITCHES:
                    raise ValueError("Unknown effect")
                command = ("work", "effects", *values, action.split("-")[1])
            elif action == "personal":
                if values[0] not in {"简短", "标准", "详细"}:
                    raise ValueError("Invalid reply length")
                command = ("personal", values[0])
            elif action.startswith("owner-"):
                _, feature, enabled = action.split("-")
                prefix = {"commands": ("naturalcommand",), "web": ("webresearch",),
                          "sources": ("webresearch", "sources")}[feature]
                command = (*prefix, enabled)
            elif action.startswith(("web-", "commands-")):
                feature, enabled = action.split("-")
                command = ("webresearch" if feature == "web" else "naturalcommand", "global", enabled)
            else:
                scope = "privatepersona" if action.startswith("private-") else "globalpersona"
                command = (scope, "set" if operation == "persona" else operation.removeprefix("persona-"), *values)
        else:
            if section in {"mine", "bot"}:
                base = ("interest", section)
            elif section == "owner-exploration":
                base = ("schedule", "owner")
            else:
                base = (section,)
            command = base if action == "status" and section not in {"recommend", "memory"} else (*base, action, *values)
        return cls(ident, section, command, action)


def _xhs_command(action, values):
    """Allow only typed settings. Confirmation can never reach a publication or comment."""
    match action, values:
        case ("status" | "enable" | "disable"), []:
            return (action,)
        case "interaction", [mode] if mode in ("off", "restricted", "full"):
            return "interact", mode
        case "auto", ["reply", state] if state in ("on", "off"):
            return "interact", "auto", "reply", state
        case ("confirm" | "cancel"), [token] if re.fullmatch("[0-9a-f]{10}", token):
            return "interact", action, token
        case "quota", [stranger, known] if all(re.fullmatch("[0-9]{1,5}", v) for v in values):
            return "interact", "quota", stranger, known
        case "explore", [state] if state in ("on", "off"):
            return "explore", state
        case ("budget" | "schedule"), [n] if re.fullmatch("[0-9]{1,2}", n):
            if int(n) <= (20 if action == "budget" else 23):
                return "explore", action, n
    raise ValueError("Unsupported XHS setting")


class BiliSettingsMailbox:
    def __init__(self, root):
        self.root = Path(root)
        self.request = self.root / "request.json"
        self.processing = self.root / "processing.json"

    def available(self):
        if self.root.is_symlink() or getattr(self.root, "is_junction", lambda: False)() or not self.root.is_dir():
            return False
        info = self.root.stat()
        return os.name == "nt" or (info.st_uid == os.getuid() and not info.st_mode & 0o077)

    @staticmethod
    def _read(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES or info.st_nlink != 1:
            raise ValueError("Invalid mailbox request file")
        with path.open("rb") as infile:
            raw = infile.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("Oversize mailbox request")
        return json.loads(raw)

    def _publish(self, name, body):
        handle = tempfile.NamedTemporaryFile(dir=self.root, prefix=".ffa-settings-", delete=False)
        path = Path(handle.name)
        try:
            with handle:
                handle.write(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(path, self.root / name)
        finally:
            path.unlink(missing_ok=True)

    def claim(self):
        if not self.available():
            return None
        if self.processing.exists():
            self._publish("result.json", {"ok": False, "applied": False, "code": "unknown",
                                         "message": "上次设置结果未知，请读取当前设置后再决定。"})
            self.processing.unlink()
        try:
            self.request.rename(self.processing)
        except FileNotFoundError:
            return None
        body = None
        try:
            body = self._read(self.processing)
            return SettingsRequest.parse(body)
        except (OSError, ValueError):
            ident = body.get("id") if isinstance(body, dict) else None
            invalid = SettingsRequest(ident, "", ()) if isinstance(ident, str) and _REQUEST.fullmatch(ident) else None
            self.finish(invalid, False, "设置请求无效或已过期，请刷新当前设置。")
            return None

    def finish(self, request, ok, message, *, code=None, applied=None):
        private = request and (request.section == "memory" or
                               request.section == "group" and request.action.startswith("memory-"))
        self._publish("result.json", {"id": request.request_id if request else None, "ok": ok, "message": message,
                                     **({"section": "memory"} if private else {}),
                                     "applied": ok if applied is None else applied,
                                     "code": code or ("applied" if ok else "rejected")})
        self.processing.unlink(missing_ok=True)

    def state(self, status, features, *, settings=None, health=None):
        result = {"status": status, "features": features}
        if settings is not None:
            result["settings"] = settings
        if health is not None:
            result["health"] = health
        self._publish("state.json", result)

def desktop_values(*, interests, interaction, exploration, recommendation, daily, now, owner_exploration=None):
    """Project stored policies without exposing account identifiers, routing or audit metadata."""
    def window(entry, *, keys=("timezone", "starts", "stops", "expires", "quota"), enabled=True):
        values = (entry or {}).get("config") or {}
        return {**{key: values[key] for key in keys if key in values},
                "enabled": enabled and values.get("expires", 0) > now,
                "permanent": values.get("expires") == PERMANENT_EXPIRY}

    daily = daily or {}
    schedule = daily.get("schedule") or {}
    daily_values = {key: daily[key] for key in ("timezone", "expires", "quota") if daily.get(key) is not None}
    if schedule:
        daily_values.update(starts=schedule["starts"], stops=schedule["stops"],
                            mode=schedule.get("mode", "window"), interval=schedule.get("interval_days", 1))
    scopes = set(daily.get("scopes") or ())
    daily_values.update(enabled=daily.get("enabled") is True,
                        permanent=daily.get("expires") == PERMANENT_EXPIRY,
                        scope=next(iter(scopes)) if len(scopes) == 1 else "both")
    recommendation_values = {"channel": "here", "quota": 1, **window(
        recommendation, keys=("timezone", "starts", "stops", "expires", "at", "channel", "quota"),
    )}
    def exploration_window(entry, default_rounds):
        config = (entry or {}).get("config") or {}
        values = window(entry, keys=("timezone", "starts", "stops", "expires"),
                        enabled=bool(entry and entry["enabled"]))
        rounds = config.get("quota", default_rounds)
        return {**values, "quota": rounds, "videos_per_run": config.get("videos_per_run", 3)}

    owner_values = exploration_window(owner_exploration, 2)
    owner_config = (owner_exploration or {}).get("config") or {}
    delivery_config = (recommendation or {}).get("config") or {}
    unified_enabled = (owner_values["enabled"] and owner_config.get("unified") is True
                       and recommendation_values["enabled"] and delivery_config.get("trigger") == "exploration"
                       and delivery_config.get("owner_schedule_revision") == owner_exploration["revision"])
    separate_schedule = ((owner_values["enabled"] and owner_config.get("unified") is not True)
                    or (recommendation_values["enabled"] and delivery_config.get("trigger") != "exploration"))
    unified_values = {**owner_values, "enabled": unified_enabled, "separate_schedule_active": separate_schedule,
                      "channel": owner_config.get("channel", recommendation_values["channel"]),
                      "send_quota": owner_config.get("send_quota", recommendation_values["quota"])}
    return {
        **{name: {"enabled": state.get("enabled") is True, "topics": list(state.get("topics", ())),
                    **({"learning": state.get("learning") is True} if name == "bot" else {})}
           for name, state in interests.items()},
        "interaction": ({"enabled": interaction.enabled, "mode": interaction.mode}
                        if hasattr(interaction, "mode") else {"enabled": interaction}),
        "schedule": exploration_window(exploration, 1),
        "owner-exploration": owner_values,
        "daily-recommendation": unified_values,
        "recommend": recommendation_values,
        "policy": daily_values,
    }
