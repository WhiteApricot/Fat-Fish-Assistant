"""Adapt governed records to LivingMemory's upstream dashboard wire format."""
import asyncio
import json
from datetime import datetime

from .page_queries import publications


def display(row):
    from .native_graph import native_id
    ident = native_id(row["id"])
    created = datetime.fromtimestamp(row["occurred"]).strftime("%Y-%m-%d %H:%M") if row["occurred"] is not None else "--"
    meta = {}
    card = row.get("card")
    if card:
        versions = "、".join(str(x["version"]) for x in card.get("history", []))
        meta["memorize_reason"] = (
            f"记忆卡 · {card['title']} · 版本 {card['version']} · {card['url']}"
            + (f" · 版本记录 {versions}" if versions else ""))
    kind = "FACT" if row["kind"] == "explicit_fact" else "GENERAL"
    return dict(id=ident, memory_id=ident, text=row["text"], content=row["text"],
                summary=row["text"], session_id="我的私聊", origin=row["kind"],
                memory_type=kind, status="active", created_at=created, updated_at=created,
                metadata=meta, importance=5, topics=[], key_facts=[])


async def native_result(page, path, session, data, params):
    from .native_graph import native_graph, native_id, native_recall
    if path == "recall/test":
        result = await page._execute(path, session, data, params)
        result["k"] = max(1, min(50, int(data.get("k", 10))))
        return native_recall(result)
    if path == "traces":
        trace = await page._execute(path, session, data, params)
        items = [dict(id=x["id"], scope="我的私聊", injected_count=0,
                      routes=[dict(name="召回测试", candidates=x["count"])]) for x in trace["items"]]
        return dict(enabled=True, persist_enabled=False, total_records=len(items), traces=items)
    if path == "traces/<trace_id>":
        result = await page._execute(path, session, data, params)
        return dict(candidates=[dict(memory_id=native_id(x["id"]), text=x["text"]) for x in result["items"]],
                    injected=[])
    if path not in {"memories", "stats", "graph/overview", "graph/query", "memories/detail",
                    "memories/update", "memories/batch-delete", "memories/export", "memories/<memory_id>/lineage"}:
        return await page._execute(path, session, data, params)
    query = str(data.get("keyword") or "").strip()[:256] if path == "memories" else ""
    rows = await asyncio.to_thread(publications, session.runtime, session.scope, query=query)
    by_id = {str(native_id(r["id"])): r for r in rows}
    if len(rows) != len(by_id):
        raise LookupError
    if path.startswith("graph/"):
        return native_graph(rows, data)
    if path == "stats":
        graph = native_graph(rows, {"full_graph": True})
        return dict(total_memories=len(rows), graph_nodes=len(graph.get("nodes", [])),
                    graph_edges=len(graph.get("edges", [])), sessions={"我的私聊": len(rows)})
    if path == "memories":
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
            row = by_id[ident]
            if session.seen.get(ident) != (row["operation"], row["revision"]):
                raise LookupError
            targets.append(row)
        # The native dashboard already presents its own explicit delete dialog.
        preview = await page._execute(path, session, {"targets": targets}, params)
        result = await page._execute(path, session, dict(targets=targets, confirmation=preview["confirmation"]), params)
        return dict(deleted_count=result["count"], failed_ids=[])
    ident = str(params.get("memory_id") or data.get("memory_id"))
    row = by_id[ident]
    if path == "memories/update":
        if session.seen.get(ident) != (row["operation"], row["revision"]):
            raise LookupError
        value = data.get("value")
        if data.get("field") == "structured" and isinstance(value, dict):
            value = value.get("content")
        elif data.get("field") != "content":
            raise NotImplementedError
        if not isinstance(value, str) or value.strip() == row["text"]:
            raise NotImplementedError
        return await page._execute(path, session, dict(row, text=value), params)
    item = await page._execute("memories/detail", session, row, {})
    session.seen[ident] = (item["operation"], item["revision"])
    return display(item)
