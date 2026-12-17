"""Project governed publications only. Always run scans off the AstrBot loop."""
import json

from .evidence import Evidence


PRIVATE_CHANNEL = "我的私聊"
BOT_CHANNEL = "肥鱼助手阅读（只读）"


def enabled_groups(runtime, scope, candidates):
    """Validate the owner-bound group snapshot and pin each opt-in revision."""
    seen = {PRIVATE_CHANNEL, BOT_CHANNEL}
    groups = {}
    if not candidates:
        return groups
    with runtime._db() as db:
        for target, name in candidates:
            if (scope.kind != "private" or target.kind != "group" or target.tenant != scope.tenant
                    or target.bot != scope.bot or target in groups or not isinstance(name, str)
                    or not name.strip() or name.strip() != name or name in seen):
                raise PermissionError
            seen.add(name)
            row = db.execute("SELECT revision FROM policy WHERE scope=? AND enabled=1",
                             (target.namespace,)).fetchone()
            if row:
                groups[target] = (name, row["revision"])
    return groups


def group_publications(runtime, groups, query=""):
    rows = []
    for target, (name, revision) in groups.items():
        for row in publications(runtime, target, query=query, group_revision=revision):
            if "card" in row and not row["card"]["consistent"]:
                continue
            rows.append(dict(row, readonly=True, channel=name))
    return rows


def dashboard_readings(runtime, scope, reading_scopes, query=""):
    """Project only verified reading cards from the owner's additional Bot scopes."""
    rows = []
    seen_urls = set()
    for target in dict.fromkeys(reading_scopes):
        if (scope.kind != "private" or target.kind not in {"private", "public"}
                or target.tenant != scope.tenant or target.bot != scope.bot or target == scope):
            raise PermissionError
        for row in publications(runtime, target, cards=True):
            if row["kind"] != "content_read" or not row["card"]["consistent"]:
                continue
            # Omit excerpts, history, source coordinates and sender information.
            card = row["card"]
            if card["url"] in seen_urls:
                continue
            seen_urls.add(card["url"])
            if query.casefold() not in (card["title"] + " " + card["url"] + " " + row["text"]).casefold():
                continue
            rows.append(dict(id=row["id"], text=row["text"], kind=row["kind"],
                             occurred=row["occurred"], operation=row["operation"], readonly=True,
                             card=dict(title=card["title"], url=card["url"], version=card["version"])))
    return rows


def publications(runtime, scope, *, query="", memory=None, cards=False, group_revision=None):
    group = group_revision is not None
    if group and (scope.kind != "group" or memory is not None):
        raise PermissionError
    namespace = scope.namespace
    points = {} if memory else {str(p["id"]): p for p in runtime.backend.scan(namespace)}
    results, checks = [], []
    grants = {}
    with runtime._db() as db:
        rows = db.execute("""
            SELECT j.*, p.memory, p.direct, s.revision AS current_revision
            FROM publication p JOIN job j USING(operation) JOIN policy s ON s.scope=p.scope
            WHERE p.scope=? AND j.scope=p.scope AND p.visible=1 AND s.enabled=1
              AND ((? IS NULL AND j.principal=?) OR
                   (j.scope_kind='group' AND s.revision=? AND j.revision=s.revision))
              AND (?=0 OR j.kind='content_read')
              AND (? IS NULL OR p.memory=?) ORDER BY j.occurred DESC, p.memory
        """, (namespace, group_revision, scope.owner, group_revision, int(cards), memory, memory))
        for row in rows:
            ref = row["authorization_ref"]
            if not ref:
                continue
            grant = (ref, row["principal"])
            if grant not in grants:
                grants[grant] = runtime._source_allowed(*grant, strict=True)
            if not grants[grant]:
                continue
            ident, operation = row["memory"], row["operation"]
            point = points.get(ident)
            card = None
            if row["kind"] == "content_read":
                card = runtime._card(db, operation)
                if not runtime.allow_cards or not card:
                    continue
            elif cards:
                continue
            if memory:
                point = next((p for p in runtime.backend.scan(namespace, operation)
                              if str(p["id"]) == ident), None)
            if not point and not card:
                raise RuntimeError("Publication missing from backend")
            item = dict(id=ident, operation=operation, revision=row["current_revision"],
                        kind=row["kind"], direct=bool(row["direct"]), occurred=row["occurred"],
                        text=card["summary"] if card else point["memory"])
            if memory:
                item["indexed"] = bool(point and point.get("indexed", False))
            if card:
                meta = (point or {}).get("metadata") or {}
                item["card"] = {k: card[k] for k in ("title", "url", "id", "version", "expires")}
                item["card"]["excerpts"] = json.loads(card["excerpts"])
                if memory:
                    # Old summaries are deliberately gone. Only show source receipts
                    # from this card generation, never resurrect prior evidence.
                    history = db.execute("""
                        SELECT j.operation,j.occurred,j.state,j.authorization_ref,
                          EXISTS(SELECT 1 FROM tombstone t WHERE t.scope=j.scope
                            AND t.event IN (j.event,j.delivery_ref)) revoked
                        FROM job j WHERE j.scope=? AND j.principal=? AND j.source_ref=?
                          AND j.kind='content_read' ORDER BY j.rowid DESC LIMIT ?
                        """, (namespace, scope.owner, card["url"], min(50, card["version"])))
                    item["card"]["history"] = [
                        dict(version=card["version"] - offset, occurred=previous["occurred"],
                             current=previous["operation"] == operation)
                        for offset, previous in enumerate(history)
                        if not previous["revoked"] and previous["state"] == "committed"
                        and previous["authorization_ref"]
                        and runtime._source_allowed(previous["authorization_ref"], scope.owner, strict=True)
                    ]
                item["card"]["consistent"] = bool(
                    point and meta.get("card_id") == card["id"]
                    and meta.get("card_version") == card["version"]
                    and point.get("expiration_date") == card["expires"]
                    and point.get("memory") == card["summary"])
            haystack = [ident, item["text"]]
            if card:
                haystack.extend((card["title"], card["url"], card["id"]))
            if query.casefold() not in " ".join(haystack).casefold():
                continue
            results.append(item)
            checks.append(Evidence(ident, item["text"], row["event"], row["kind"], row["occurred"],
                                   bool(row["direct"]), namespace, row["current_revision"],
                                   card_id=card["id"] if card else None,
                                   card_version=card["version"] if card else None))
    if not runtime.evidence_active_now(checks):
        raise LookupError
    return results


def job_status(runtime, scope, operation):
    with runtime._db() as db:
        row = db.execute("SELECT state,authorization_ref FROM job WHERE operation=? AND scope=? AND principal=?",
                         (operation, scope.namespace, scope.owner)).fetchone()
        if not row or not row["authorization_ref"] or not runtime._source_allowed(
                row["authorization_ref"], scope.owner):
            raise PermissionError
        return row["state"]
