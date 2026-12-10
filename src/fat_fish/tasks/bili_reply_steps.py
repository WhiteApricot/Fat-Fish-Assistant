"""Shared evidence steps for automatic and owner-requested Bilibili replies."""

from fat_fish.external_platform import bili_reply_candidates


async def classify_reply(classify, message, proof, authorize, *, direct_video):
    intent, reason = await classify(message, proof, authorize)
    if reason and (reason != "mention_classification_unavailable" or not direct_video):
        return None, reason
    return intent or {"action": "ordinary"}, None


async def collect_context(target, proof, intent, coords, *, authorize, allow_fetch, lookup_public_card):
    explicit = intent is not None and intent["action"] == "read"
    conversational = proof["candidate"].get("trigger") in {"owned_post_comment", "direct_reply"}
    if lookup_public_card is not None and (explicit or conversational):
        return await bili_reply_candidates.read_reply_context(
            target, proof, authorize, intent=intent if explicit else None, coords=coords,
            allow_fetch=allow_fetch, lookup_public_card=lookup_public_card,
        )
    if explicit:
        return await bili_reply_candidates.read_mention_context(
            target, proof, authorize, intent=intent, coords=coords, allow_fetch=allow_fetch,
        )
    return None
