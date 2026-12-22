"""One bounded run of the XHS public interaction worker."""

from dataclasses import replace
import logging
import time

from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.external_platform.xhs_interaction import Intent
from fat_fish.external_platform.xhs_interaction_policy import fingerprint
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.reading_recall import background

logger = logging.getLogger(__name__)


async def _deliver(client, db, intent):
    # Claim has already committed. A transport exception must not unlock the operation.
    result = await client.submit_interaction(intent)
    return db.reconcile(intent.operation, **result)


async def process_notifications(client, propose, authorize, *, memory=None, limit=5,
                                policy_override=None, mention_classifier=None,
                                include_existing=False, max_replies=1):
    """propose receives public text only. No conversation history or model actions."""
    db = client.interaction_ledger()
    stored_policy = db.policy()
    policy = policy_override if policy_override is not None else stored_policy
    async def load(note, cid):
        targeted = getattr(client, "notification_evidence", None)
        if targeted is not None:
            return await targeted(note, cid)
        return await client.interaction_evidence(note, "")

    if policy.mode == "off" or "reply" not in policy.automatic or not await authorize():
        return []
    results = []
    snapshots = {}
    started = time.monotonic()
    try:
        events = await client.poll_interactions(include_existing=include_existing)
    except TypeError:
        events = await client.poll_interactions()
    for note, cid in events[:limit]:
        if time.monotonic() - started >= 90:
            break
        if not await authorize() or db.policy() != stored_policy:
            break
        op_id = fingerprint(db.bot, note, cid)
        with db.transaction() as con:
            if con.execute("SELECT 1 FROM xhs_action WHERE bot=? AND op=?", (db.bot, op_id)).fetchone():
                db.ack(note, cid)
                continue
        try:
            if note not in snapshots:
                snapshots[note] = await load(note, cid)
            e = snapshots[note]
        except Unavailable as exc:
            logger.warning("XHS notification evidence unavailable note=%s (%s)", note[-6:], str(exc)[:100])
            continue
        except (ValueError, LookupError, TypeError) as exc:
            logger.warning("XHS notification evidence skipped note=%s (%s: %s)", note[-6:], type(exc).__name__, str(exc)[:100])
            db.ack(note, cid)
            continue
        parent = e.detail.comments.get(cid)
        if not parent or e.detail.id != note or e.bot != db.bot:
            logger.info("XHS notification skipped reason=comment_not_loaded note=%s cid=%s", note[-6:], cid[-6:])
            db.ack(note, cid)
            continue
        relation = e.detail.relation(cid, db.bot, verified_mentions=e.mentions)
        if any(reply.author == db.bot and reply.parent == cid and reply.target == parent.author
               for reply in e.detail.comments.values()):
            db.ack(note, cid)
            continue
        i = Intent(fingerprint(db.bot, note, cid), "reply", note, e.detail.author,
                   policy.revision, "preview", cid, parent.author)
        if (not policy.permits(i, e, manual=False) or sensitive_information(parent.body)
                or not isinstance(e.detail.title, str) or sensitive_information(e.detail.title)):
            logger.info(
                "XHS notification skipped reason=policy_rejected note=%s cid=%s public=%s relation=%s mode=%s",
                note[-6:], cid[-6:], e.public, relation, policy.mode,
            )
            db.ack(note, cid)
            continue
        if not await authorize() or db.policy() != stored_policy:
            break
        trigger_map = {
            "own_note": "owned_post_comment",
            "direct": "direct_reply",
            "mention": "verified_mention",
        }
        candidate = {
            "trigger": trigger_map.get(relation, "direct_reply"),
            "public_title": e.detail.title[:150],
            "text": parent.body[:500],
        }
        if parent.parent and (grandparent := e.detail.comments.get(parent.parent)):
            if not sensitive_information(grandparent.body):
                candidate["public_parent_comment"] = grandparent.body[:300]
        ctx_parts = []
        if isinstance(e.detail.body, str) and e.detail.body.strip() and not sensitive_information(e.detail.body):
            ctx_parts.append(e.detail.body.strip()[:800])
        recent_comments = [
            c.body[:160] for c in list(e.detail.comments.values())[:6]
            if c.id != cid and c.active and not sensitive_information(c.body)
        ][:5]
        if recent_comments:
            ctx_parts.append("评论参考：" + " / ".join(recent_comments))
        if ctx_parts:
            candidate["context"] = {
                "kind": "dynamic",
                "text": "\n".join(ctx_parts)[:1800],
                "coverage": "dynamic_body",
            }
        if relation == "mention" and mention_classifier is not None:
            intent_action = await mention_classifier(candidate)
            if intent_action == "ignore":
                logger.info("XHS notification skipped reason=mention_ignored note=%s cid=%s", note[-6:], cid[-6:])
                db.ack(note, cid)
                continue
            if intent_action == "ordinary":
                candidate["mention_reply_mode"] = "ordinary"
        url = "https://www.xiaohongshu.com/explore/" + note
        hits = ()
        if memory:
            hits = await memory.related_readings(url, e.detail.title, parent.body, limit=3)
            if hits and memory.related_active(url, hits):
                candidate["reading_background"] = background(hits)
        text = await propose(candidate)
        if (not isinstance(text, str) or not text.strip() or len(text) > 300
                or sensitive_information(text) or any(s in text for s in ("@", "＠", "://"))):
            logger.info("XHS notification skipped reason=propose_empty note=%s cid=%s", note[-6:], cid[-6:])
            db.ack(note, cid)
            continue
        i = replace(i, body=text)
        try:
            fresh = await load(note, cid)
        except (Unavailable, ValueError, LookupError, TypeError):
            logger.info("XHS notification skipped reason=fresh_unavailable note=%s cid=%s", note[-6:], cid[-6:])
            continue
        if not await authorize():
            break
        if (fresh.detail.comments.get(cid) != parent or fresh.detail.title != e.detail.title
                or (hits and not memory.related_active(url, hits))):
            logger.info("XHS notification skipped reason=fresh_changed note=%s cid=%s", note[-6:], cid[-6:])
            db.ack(note, cid)
            continue
        if db.claim(i, fresh, policy, int(time.time()), expected_policy=stored_policy):
            db.ack(note, cid)
            snapshots.pop(note, None)
            results.append(await _deliver(client, db, i))
            if len(results) >= max_replies:
                break
        else:
            logger.info("XHS notification skipped reason=claim_failed note=%s cid=%s", note[-6:], cid[-6:])
        db.ack(note, cid)
    logger.info("XHS interaction batch finished candidates=%d replies=%d elapsed_seconds=%.1f",
                min(len(events), limit), len(results), time.monotonic() - started)
    return results
