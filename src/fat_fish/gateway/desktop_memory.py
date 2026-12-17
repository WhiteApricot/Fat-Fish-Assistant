"""Owner-only private memory controls. Never put search results in settings snapshots."""
import asyncio
import hashlib
import re
import time
from urllib.parse import urlsplit

from fat_fish.communication.model import key
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.gateway_runtime import _REPORTED
from fat_fish.memory.page_queries import dashboard_readings, publications
from fat_fish.memory.runtime import SourceEvent
from fat_fish.persona.chat_settings import LockedSetting


def _handle(scope, row):
    # A correction must target the same publication in the same opt-in revision.
    value = key(scope.namespace, row["id"], row["operation"], str(row["revision"]))
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def _lines(rows, scope, cards):
    for row in rows:
        card = row.get("card")
        if bool(card) != cards or sensitive_information(row["text"]):
            continue
        text = " ".join(row["text"].split())[:240]
        if card:
            if not card.get("consistent", True) or sensitive_information(card["title"]):
                continue
            domain = urlsplit(card["url"]).hostname or "来源未知"
            title = " ".join(card["title"].split())[:80]
            yield f"{title} · {domain[:100]} · {text}"
        else:
            source = "本人记录" if row["direct"] else "私聊提炼"
            yield f"{_handle(scope, row)} · {source} · {text}"


def _search(bridge, runtime, scope, query, cards):
    rows = publications(runtime, scope, query=query, cards=cards)
    if cards:
        rows.extend(dashboard_readings(runtime, scope, bridge.reading_scopes(scope), query))
        rows.sort(key=lambda item: item["occurred"] or 0, reverse=True)
    # Keep even non-BMP results below the shared receipt limit.
    from itertools import islice
    return "\n".join(islice(_lines(rows, scope, cards), 6)) or "没有找到相关内容。"


async def apply(gateway, request, account, principal, still_owner):
    bridge = getattr(gateway, "memory_bridge", None)
    runtime = getattr(bridge, "runtime", None)
    if not runtime or not runtime.ready:
        return LockedSetting("长期记忆当前不可用，请检查记忆服务。")

    def current():
        if not still_owner() or bridge.runtime is not runtime or not bridge.options():
            raise PermissionError
        scope, ref = bridge.dashboard_scope()
        if scope.kind != "private" or scope.owner != principal:
            raise PermissionError
        return scope, ref

    section, action, *args = request.command
    if section != "memory" or action != request.action:
        raise ValueError
    try:
        scope, ref = await asyncio.to_thread(current)
        if action in {"on", "off", "status"}:
            if action != "status":
                await runtime.set_enabled(scope, action == "on")
            enabled = await runtime.enabled(scope)
            if action != "status" and enabled != (action == "on"):
                raise PermissionError
            result = "主人私聊的长期记忆已开启。" if enabled else "主人私聊的长期记忆已暂停。"
        elif not await runtime.enabled(scope):
            return LockedSetting("主人私聊的长期记忆已暂停，请先开启。")
        elif action in {"search", "cards"}:
            if action == "cards" and not runtime.allow_cards:
                return LockedSetting("未启用内容卡。")
            result = await asyncio.to_thread(_search, bridge, runtime, scope, args[0], action == "cards")
            if not await runtime.enabled(scope):
                raise PermissionError
        elif action == "update":
            handle, text = args
            if not re.fullmatch("[0-9a-f]{24}", handle) or _REPORTED.search(text) or sensitive_information(text):
                return LockedSetting("请核对记忆编号，仅填写本人明确且不含敏感信息的事实。")
            rows = await asyncio.to_thread(publications, runtime, scope)
            targets = [row for row in rows if "card" not in row and _handle(scope, row) == handle
                       and not sensitive_information(row["text"])]
            if len(targets) != 1:
                return LockedSetting("记忆已变化或不可见，请重新检索。")
            target, = targets
            if await asyncio.to_thread(current) != (scope, ref):
                raise PermissionError
            ident = hashlib.sha256(key("desktop-memory", ref, request.request_id).encode()).hexdigest()
            event = SourceEvent(ident, scope, text, principal, role="confirmed", occurred_at=time.time(),
                                source_ref=ident, authorization_ref=ref)
            status = await runtime.correct(scope, target["id"], event, expected_revision=target["revision"])
            if status not in {"accepted", "duplicate"}:
                return LockedSetting("暂未受理更正，请重新检索并核对。")
            result = "更正已交给后台处理，请稍后重新检索核对。"
        else:
            raise ValueError
        if await asyncio.to_thread(current) != (scope, ref):
            raise PermissionError
        return result
    except (LookupError, RuntimeError, OSError):
        return LockedSetting("记忆服务暂不可用或授权已变化，请重新检查。")
