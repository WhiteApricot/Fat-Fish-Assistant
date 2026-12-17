"""Adapt governed records to LivingMemory's upstream dashboard wire format."""
import asyncio
import json
from datetime import datetime

from .native_graph import channel_for, channel_rows
from .page_queries import BOT_CHANNEL, PRIVATE_CHANNEL, dashboard_readings, group_publications, job_status, publications


def display(row):
    from .native_graph import native_id
    ident = native_id(row["id"])
    created = datetime.fromtimestamp(row["occurred"]).strftime("%Y-%m-%d %H:%M") if row["occurred"] is not None else "--"
    meta = {}
    card = row.get("card")
    if row.get("channel"):
        meta.update(readonly=True, memorize_reason=f"群聊记忆（只读） · {row['channel']}")
    elif row.get("readonly"):
        meta.update(readonly=True, memorize_reason=f"{BOT_CHANNEL} · {card['title']} · 版本 {card['version']} · {card['url']}")
    elif card:
        versions = "、".join(str(x["version"]) for x in card.get("history", []))
        meta["memorize_reason"] = (
            f"记忆卡 · {card['title']} · 版本 {card['version']} · {card['url']}"
            + (f" · 版本记录 {versions}" if versions else ""))
    kind = "FACT" if row["kind"] == "explicit_fact" else "GENERAL"
    meta.update(memory_type=kind, status="active")
    return dict(id=ident, memory_id=ident, text=row["text"], content=row["text"],
                summary=row["text"], session_id=channel_for(row), origin=row["kind"], readonly=bool(row.get("readonly")),
                memory_type=kind, status="active", created_at=created, updated_at=created,
                metadata=meta, importance=5, topics=[], key_facts=[])


async def native_result(page, path, session, data, params, *, reading_scopes=(), groups=None):
    from .native_graph import native_graph, native_id, native_recall
    from .native_overview import OVERVIEW_PATHS, native_overview
    groups = groups or {}
    if path in OVERVIEW_PATHS:
        return await asyncio.to_thread(native_overview, path, session.runtime, session.scope, reading_scopes, groups)
    channels = {session.scope: PRIVATE_CHANNEL, **dict.fromkeys(reading_scopes, BOT_CHANNEL)}
    channels.update({target: name for target, (name, _) in groups.items()})
    if path == "recall/test":
        result = await page._execute(path, session, data, params, channels=channels)
        result["k"] = max(1, min(50, int(data.get("k", 10))))
        response = native_recall(result)
        response["session_id_filter"] = data.get("session_id")
        return response
    if path == "traces/stats":
        return await page._execute(path, session, data, params, channels=channels)
    if path == "traces":
        trace = await page._execute(path, session, data, params, channels=channels)
        names = {target.namespace: name for target, name in channels.items()}
        items = [dict(id=x["id"], scope="、".join(dict.fromkeys(names[h.scope] for h in session.traces[x["id"]])),
                      injected_count=0,
                      routes=[dict(name="召回测试", candidates=x["count"])]) for x in trace["items"]]
        return dict(enabled=True, persist_enabled=False, total_records=len(items), traces=items)
    if path == "traces/<trace_id>":
        result = await page._execute(path, session, data, params, channels=channels)
        return dict(candidates=[dict(memory_id=native_id(x["id"]), text=x["text"]) for x in result["items"]],
                    injected=[])
    if path not in {"channels", "memories", "graph/overview", "graph/query", "memories/detail",
                    "memories/update", "memories/batch-delete", "memories/export", "memories/<memory_id>/lineage"}:
        return await page._execute(path, session, data, params)
    query = str(data.get("keyword") or "").strip()[:256] if path == "memories" else ""
    rows = await asyncio.to_thread(publications, session.runtime, session.scope, query=query)
    if groups:
        rows.extend(await asyncio.to_thread(group_publications, session.runtime, groups, query))
    if reading_scopes:
        readings = await asyncio.to_thread(dashboard_readings, session.runtime, session.scope, reading_scopes, query)
        rows.extend(readings)
    if groups or reading_scopes:
        rows.sort(key=lambda row: row["occurred"] or 0, reverse=True)
    by_id = {str(native_id(r["id"])): r for r in rows}
    if len(rows) != len(by_id):
        raise LookupError
    if path == "channels":
        channels = []
        for name in (PRIVATE_CHANNEL, BOT_CHANNEL, *(name for name, _ in groups.values())):
            group = [r for r in rows if channel_for(r) == name]
            if group or name != BOT_CHANNEL:
                latest = max((r["occurred"] for r in group if r["occurred"] is not None), default=None)
                channels.append(dict(scope=name, platform="FFA", channel_id=name,
                                     memory_count=len(group), latest_create_time=latest))
        return dict(channels=channels)
    if path.startswith("graph/"):
        return native_graph(rows, data)
    if path == "memories":
        rows = channel_rows(rows, data)
        if data.get("status") not in (None, "", "all", "active"):
            rows = []
        if data.get("type") not in (None, "", "all"):
            rows = [r for r in rows if display(r)["memory_type"] == data["type"]]
        if data.get("sort") in ("oldest", "created_asc"):
            rows.reverse()
        size = min(200, max(1, int(data.get("page_size", 20))))
        number = max(1, int(data.get("page", 1)))
        selected = rows[(number-1)*size:number*size]
        for row in selected:
            if not row.get("readonly"):
                session.seen[str(native_id(row["id"]))] = (row["operation"], row["revision"])
        return dict(items=list(map(display, selected)), total=len(rows), page=number,
                    page_size=size, has_more=number*size < len(rows), personas=[])
    if path == "memories/export":
        ids = data.get("memory_ids") or list(by_id)
        items = [dict(id=k, kind=by_id[str(k)]["kind"], length=len(by_id[str(k)]["text"])) for k in ids]
        return dict(filename="memories.json", mime_type="application/json", memory_count=len(items),
                    content=json.dumps(items, ensure_ascii=False))
    if path == "memories/batch-delete":
        ids = data.get("memory_ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20:
            raise ValueError
        targets = []
        for ident in map(str, ids):
            if ident not in by_id:
                raise LookupError
            row = by_id[ident]
            if row.get("readonly"):
                raise PermissionError
            if session.seen.get(ident) != (row["operation"], row["revision"]):
                raise LookupError
            targets.append(row)
        # The native dashboard already presents its own explicit delete dialog.
        preview = await page._execute(path, session, {"targets": targets}, params)
        result = await page._execute(path, session, dict(targets=targets, confirmation=preview["confirmation"]), params)
        return dict(deleted_count=result["count"], failed_ids=[])
    ident = str(params.get("memory_id") or data.get("memory_id"))
    if ident not in by_id:
        raise LookupError
    row = by_id[ident]
    if row.get("readonly"):
        if path == "memories/detail":
            return display(row)
        if path.endswith("/lineage"):
            return dict(memory=display(row), sources=[dict(content=row["card"]["url"])] if row.get("card") else [])
        raise PermissionError
    if path == "memories/update":
        if session.seen.get(ident) != (row["operation"], row["revision"]):
            raise LookupError
        value = data.get("value")
        if data.get("field") == "structured" and isinstance(value, dict):
            shown = display(row)
            if (value.get("topics") or value.get("key_facts") or
                    value.get("type", shown["memory_type"]) != shown["memory_type"] or
                    value.get("status", "active") != "active" or
                    value.get("importance", shown["importance"]) != shown["importance"]):
                raise NotImplementedError
            value = value.get("content")
        elif data.get("field") != "content":
            raise NotImplementedError
        if not isinstance(value, str) or value.strip() == row["text"]:
            raise NotImplementedError
        result = await page._execute(path, session, dict(row, text=value), params)
        await wait_committed(session, result["operation"])
        return dict(status="committed")
    item = await page._execute("memories/detail", session, row, {})
    session.seen[ident] = (item["operation"], item["revision"])
    if path.endswith("/lineage"):
        card = item.get("card")
        return dict(memory=display(item), sources=[dict(content=card["title"] + " · " + card["url"])] if card else [])
    return display(item)


async def wait_committed(session, operation):
    # A native save triggers an immediate reload. Do not acknowledge queued
    # changes until the same publication used for chat is actually committed.
    async with asyncio.timeout(10):
        while True:
            state = await asyncio.to_thread(job_status, session.runtime, session.scope, operation)
            if state == "committed":
                return
            if state not in {"pending", "applying", "receipt"}:
                raise LookupError
            await asyncio.sleep(.08)
