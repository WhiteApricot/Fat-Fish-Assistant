"""Re-publish only verified Bot account summaries. Never promote a user's chat."""
import asyncio
import json

from fat_fish.communication.model import key
from .runtime import ContentCard, SourceEvent


def _candidates(runtime, target):
    from fat_fish.integrations.bilibili_read import resolve

    with runtime._db() as db:
        rows = db.execute("""
            SELECT j.*, c.title,c.url,c.summary,c.expires
            FROM content_card c JOIN job j USING(operation) JOIN publication p USING(operation)
            JOIN policy s ON s.scope=j.scope
            WHERE p.visible=1 AND p.scope=c.scope AND c.scope=j.scope AND s.enabled=1
              AND j.kind='content_read' AND j.scope_kind='private' AND j.state='committed'
              AND j.source_ref=c.url AND j.replaces IS NULL
              AND (j.authorization_ref LIKE '%ffa-reader%' OR j.authorization_ref LIKE '%owner-bili-evidence%')
              AND NOT EXISTS (SELECT 1 FROM content_card newer WHERE newer.scope=? AND newer.url=c.url)
            ORDER BY j.occurred DESC""", (target.namespace,)).fetchall()
    seen = set()
    for row in rows:
        if row["url"] in seen or not runtime._unexpired(row["expires"]):
            continue
        if not runtime._source_allowed(row["authorization_ref"], row["principal"]):
            continue
        auth = json.loads(row["authorization_ref"])
        if len(auth) == 6 and auth[:2] == ["ffa-reader", "account"]:
            uid, principal, room, sender = auth[2:]
        elif len(auth) == 5 and auth[0] == "owner-bili-evidence":
            uid, principal, room, sender = auth[1:]
        else:
            continue
        reference = resolve(row["url"])
        if not reference or reference.kind not in {"dynamic", "video"} or reference.url != row["url"]:
            continue
        seen.add(row["url"])
        yield SourceEvent(row["event"], target, row["summary"], target.owner,
                          source_kind="content_read", role="confirmed", occurred_at=row["occurred"],
                          source_ref=row["url"], delivery_ref=row["delivery_ref"],
                          authorization_ref=key("ffa-reader", "account-read", uid, principal, room, sender),
                          card=ContentCard(row["title"], row["summary"], row["url"], expires=row["expires"]))


async def publish_account_cards(bridge, runtime):
    target = bridge._reading_scope()
    for event in await asyncio.to_thread(lambda: list(_candidates(runtime, target))):
        await runtime.submit(event)
