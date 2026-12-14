"""Read-only SystemPage data for a single verified private memory scope."""
from collections import Counter
from math import isfinite

from .native_graph import native_id
from .page_queries import BOT_CHANNEL, PRIVATE_CHANNEL, dashboard_readings, group_publications, publications

OVERVIEW_PATHS = {"stats", "backups", "consolidation/status"}


def native_overview(path, runtime, scope, reading_scopes=(), groups=None):
    if scope.kind != "private":
        raise PermissionError
    # Native backups and consolidation are not available to managed sessions.
    # Never enumerate the host backup directory or the engine-wide atom store.
    if path == "backups":
        return dict(enabled=False, backups=[])
    if path == "consolidation/status":
        return dict(config=dict(enabled=False), consolidated_count=0, archived_count=0)
    if path != "stats":
        raise NotImplementedError

    # The governed publication projection strips raw metadata. Join only the
    # numeric importance of a matching publication; never use global statistics.
    scores = {}
    for point in runtime.backend.scan(scope.namespace):
        meta = point.get("metadata") or {}
        score = meta.get("importance")
        if type(score) in (float, int) and 0 <= score <= 10 and isfinite(score):
            scores[str(point["id"]), meta.get("ffa_operation_id")] = score
    rows = publications(runtime, scope)
    sessions = {PRIVATE_CHANNEL: len(rows)} if rows else {}
    readings = dashboard_readings(runtime, scope, reading_scopes)
    if readings:
        sessions[BOT_CHANNEL] = len(readings)
        rows.extend(readings)
    if groups:
        grouped = group_publications(runtime, groups)
        totals = Counter(row["channel"] for row in grouped)
        sessions.update({name: totals[name] for name, _ in groups.values()})
        rows.extend(grouped)
    count = len(rows)
    if len({native_id(row["id"]) for row in rows}) != count:
        raise LookupError
    buckets = {f"{i}-{i+1}": 0 for i in range(10)}
    operations = Counter()
    for row in rows:
        operation = row["operation"]
        if operation:
            operations[operation] += 1
        score = scores.get((str(row["id"]), operation))
        if score is not None:
            index = min(9, int(score * 10 if score <= 1 else score))
            buckets[f"{index}-{index+1}"] += 1

    # Native graph uses a star per operation, including in full-graph mode.
    return dict(total_memories=count, sessions=sessions,
                recent_sessions=[dict(session_id=k, message_count=v) for k, v in sessions.items()],
                status_breakdown=dict(active=count, archived=0, deleted=0),
                graph_nodes=count, graph_edges=sum(n - 1 for n in operations.values()),
                importance_distribution=buckets, atom_breakdown={}, atom_count=0)
