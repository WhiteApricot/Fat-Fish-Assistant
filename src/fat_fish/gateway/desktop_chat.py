"""Shared private and global chat preferences, scoped to the current principal."""

import asyncio
from types import SimpleNamespace

from fat_fish.communication.model import ChatKind, Conversation, MessageEvent
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission
from fat_fish.persona.chat_settings import FEATURES, LockedSetting
from fat_fish.persona.persona_settings import persona_catalog


def rows(settings, scope, note):
    return [{"id": str(number), "text": text} for number, text in persona_catalog(settings, scope, note)["rows"]]


def values(settings, principal, role):
    effective = settings.features()
    length = settings.get("preferences", {}).get(principal)
    private = settings.get("private_persona_notes", {}).get(principal, "")
    result = {
        "usageMode": "daily" if settings.daily else "developer",
        "features": {name: effective.get(name) is True for name in FEATURES},
        "commands": {"owner": settings.get("naturalcommand", {}).get(principal, True) is True},
        "personal": length if length in ("简短", "标准", "详细") else "标准",
        "ownerWeb": settings.get("webresearch", {}).get(principal, True) is True,
        "ownerSources": settings.get("websearch_sources", {}).get(principal, True) is True,
        "privatePersonaRows": rows(settings, "private:" + principal, private),
    }
    if role >= Role.ADMIN:
        # Keep saved developer preferences separate from daily mode's effective value.
        result["commands"]["global"] = settings.get("global_features", {}).get("naturalcommand") is True
        result["persona"] = settings.get("global_persona_notes", "")
        result["personaRows"] = rows(settings, "global", result["persona"])
    return result


def command(gateway, runtime, message, admission, allowed):
    extras = {}
    result = gateway.chat_settings.command(SimpleNamespace(set_extra=extras.__setitem__), message,
                                           admission, runtime.permissions, allowed)
    if not allowed():
        raise PermissionError("Authorization changed")
    if (message.text.split(maxsplit=1)[0] in {"/privatepersona", "/globalpersona", "/grouppersona"}
            and not extras.get("_ffa_persona_changed")):
        return LockedSetting(result)
    return result


async def apply(gateway, runtime, request, account, principal, role, allowed):
    words = request.command
    if words[0] not in {"personal", "privatepersona", "globalpersona", "naturalcommand", "webresearch"}:
        raise PermissionError("Unsupported chat setting")
    if role < Role.ADMIN and (words[0] == "globalpersona" or words[0] in FEATURES and words[1] == "global"):
        raise PermissionError("Global administrator required")
    room = Conversation(account.provider, account.subject, ChatKind.PRIVATE, account.subject, account.subject)
    message = MessageEvent(room, account, request.request_id, 0, "/" + " ".join(words))
    result = await asyncio.to_thread(command, gateway, runtime, message,
                                     Admission(principal, role, "private"), allowed)
    if words[0] in {"naturalcommand", "webresearch", "personal"}:
        settings = await asyncio.to_thread(gateway.chat_settings.read)
        if not await asyncio.to_thread(allowed):
            raise PermissionError("Identity changed")
        if words[0] == "naturalcommand" and settings.daily:
            return LockedSetting("日常模式下自然语言指令始终开启，开发者模式的设置未更改。")
        if words[0] == "personal":
            if settings.get("preferences", {}).get(principal) != words[1]:
                raise ValueError("Reply length not applied")
        else:
            if words[1] == "global":
                applied = settings.features().get(words[0]) is True
            elif words[1] == "sources":
                applied = settings.get("websearch_sources", {}).get(principal, True) is True
            else:
                # A disabled global switch masks the private setting, even for an off request.
                if settings.features().get(words[0]) is not True:
                    raise ValueError("Global feature disabled")
                applied = settings.get(words[0], {}).get(principal, True) is True
            if applied != (words[-1] == "on"):
                raise ValueError("Chat preference not applied")
    return result
