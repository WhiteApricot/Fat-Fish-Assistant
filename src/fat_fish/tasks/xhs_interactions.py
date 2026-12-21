"""One bounded run of the XHS public interaction worker."""

from dataclasses import replace
import time

from fat_fish.external_platform.xhs_interaction import Intent
from fat_fish.external_platform.xhs_interaction_policy import fingerprint
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.reading_recall import background


async def _deliver(client, db, intent):
    # Claim has already committed. A transport exception must not unlock the operation.
    result = await client.submit_interaction(intent)
    return db.reconcile(intent.operation, **result)


async def process_notifications(client, propose, authorize, *, memory=None, limit=5):
    """propose receives public text only. No conversation history or model actions."""
    db = client.interaction_ledger()
    policy = db.policy()
    if policy.mode == "off" or "reply" not in policy.automatic or not await authorize():
        return []
    results = []
    for note, cid in (await client.poll_interactions())[:limit]:
        if not await authorize() or db.policy() != policy:
            break
        e = await client.interaction_evidence(note, "")
        parent = e.detail.comments.get(cid)
        if not parent or e.detail.id != note or e.bot != db.bot:
            db.ack(note, cid)
            continue
        i = Intent(fingerprint(db.bot, note, cid), "reply", note, e.detail.author,
                   policy.revision, "preview", cid, parent.author)
        if (not policy.permits(i, e, manual=False) or sensitive_information(parent.body)
                or not isinstance(e.detail.title, str) or sensitive_information(e.detail.title)):
            db.ack(note, cid)
            continue
        if not await authorize() or db.policy() != policy:
            break
        candidate = {"public_title": e.detail.title[:150], "text": parent.body[:500]}
        url = "https://www.xiaohongshu.com/explore/" + note
        hits = ()
        if memory:
            hits = await memory.related_readings(url, e.detail.title, parent.body, limit=3)
            if hits and memory.related_active(url, hits):
                candidate["reading_background"] = background(hits)
        text = await propose(candidate)
        if (not isinstance(text, str) or not text.strip() or len(text) > 300
                or sensitive_information(text) or any(s in text for s in ("@", "＠", "://"))):
            db.ack(note, cid)
            continue
        i = replace(i, body=text)
        fresh = await client.interaction_evidence(note, "")
        if not await authorize():
            break
        if (fresh.detail.comments.get(cid) != parent or fresh.detail.title != e.detail.title
                or (hits and not memory.related_active(url, hits))):
            db.ack(note, cid)
            continue
        if db.claim(i, fresh, policy, int(time.time())):
            db.ack(note, cid)
            results.append(await _deliver(client, db, i))
            break  # one write per run, no pressure on account limits
        db.ack(note, cid)
    return results
