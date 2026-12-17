"""Native LivingMemory dashboard projections over already authorized publications."""
from collections import Counter
from hashlib import sha256

from .page_queries import BOT_CHANNEL, PRIVATE_CHANNEL


def channel_for(row):
    return row.get("channel") or (BOT_CHANNEL if row.get("readonly") else PRIVATE_CHANNEL)


def channel_rows(rows, data):
    """Filter authorized rows before keyword, focus, edge and pagination logic."""
    requested = data.get("session_id")
    if requested is None:
        return rows
    if not isinstance(requested, str):
        raise ValueError
    name = requested.strip()
    return [row for row in rows if channel_for(row) == name] if name else rows


def native_id(value):
    """A stable JS-safe display id, never an authorization credential."""
    key = str(value)
    if key.isascii() and key.isdecimal() and len(key) <= 16 and not key.startswith("0"):
        if int(key) < 2**53:
            return int(key)
    return int(sha256(key.encode()).hexdigest()[:13], 16) or 1


def native_recall(result):
    """Expose only native ranked cards without synthetic scores or backend identifiers."""
    items = result["items"]
    k = int(result.get("k", len(items)))
    if k < 0:
        raise ValueError
    items = items[:k]
    results = [dict(memory_id=native_id(hit["id"]), content=hit["text"],
                    metadata=dict(memory_type="FACT" if hit["kind"] == "explicit_fact" else "GENERAL",
                                  status="active", source_kind=hit["kind"]))
               for hit in items]
    for item, hit in zip(results, items):
        if hit.get("channel"):
            item["metadata"]["session_id"] = hit["channel"]
    return dict(trace=result["trace"], results=results, k=k)


def native_graph(rows, data):
    """Build a bounded graph without querying the backend or exposing operation identifiers.

    Only consider the supplied visible publications. Within one extraction, link
    each further fact to the first one, keeping even large batches linear.
    """
    rows = channel_rows(rows, data)
    focus = data.get("memory_id")
    keyword = str(data.get("query") or "").strip()[:256].casefold()
    query = bool(keyword or focus is not None)
    if keyword:
        rows = [row for row in rows if keyword in row["text"].casefold()
                or keyword in row.get("card", {}).get("title", "").casefold()]
    if focus is not None:
        matches = [row for row in rows if str(native_id(row["id"])) == str(focus)]
        if len(matches) > 1:
            raise ValueError
        rows = matches + [row for row in rows if matches and matches[0].get("operation")
                          and row["operation"] == matches[0]["operation"] and row is not matches[0]]
    full = not query and str(data.get("full_graph")).lower() == "true"
    default = 24 if query else 80
    limit = len(rows) if full else min(500, int(data.get("limit_memories", default)),
                                      int(data.get("limit_nodes", default)))
    edge_limit = len(rows) if full else min(1000, int(data.get("limit_edges", 120)))
    if min(limit, edge_limit) < 0:
        raise ValueError
    nodes, anchors, memories, edges = {}, {}, [], []
    for row in rows[:limit]:
        ident = native_id(row["id"])
        if ident in nodes:
            raise ValueError
        text = row["text"]
        kind = "summary" if row["kind"] == "content_read" else "fact"
        label = " ".join(text.split())[:96]
        nodes[ident] = dict(id=ident, label=label, type=kind, weight=1, degree=0, memory_count=1)
        memories.append(dict(memory_id=ident, content=text, summary=label, status="active",
                             memory_type="FACT" if row["kind"] == "explicit_fact" else "GENERAL", node_ids=[ident]))
        operation = row.get("operation")
        if operation and len(edges) < edge_limit:
            anchor = anchors.setdefault(operation, ident)
            if anchor != ident:
                edges.append(dict(id=len(edges) + 1, source=anchor, target=ident,
                                  relation_type="same_operation", memory_id=ident, weight=1))
                nodes[anchor]["degree"] += 1
                nodes[anchor]["memory_count"] += 1
                nodes[ident]["degree"] += 1
    vertices = list(nodes.values())
    snapshot = dict(nodes=vertices, edges=edges, memories=memories)
    summary = dict(node_count=len(nodes), edge_count=len(edges), memory_count=len(memories),
                   node_type_breakdown=dict(Counter(n["type"] for n in vertices)))
    return dict(enabled=True, mode="query" if query else "overview", snapshot=snapshot,
                summary=summary, matched_node_ids=list(nodes) if query else [],
                nodes=vertices, edges=edges, truncated=len(rows) > limit)
