"""Schedule-specific handling for Bilibili reply tasks."""

import asyncio
import os

from fat_fish.integrations import bilibili_read
from fat_fish.external_platform.dsh_sessions import SessionScope
from fat_fish.tasks.bili_reply_steps import classify_reply, collect_context
from fat_fish.tasks.executor import ReadSlice
from fat_fish.memory.reading_recall import active_refs, background, references


MIN_EXPLORATION_VIDEO_VIEWS = 300
PRIVATE_RECOMMENDATION_SUBTITLE_CHARS = 2200
PRIVATE_RECOMMENDATION_SUBTITLE_LINES = 36



async def _reply_background(bridge, target, proof, candidate, checkpoint):
    context = candidate.get("context")
    title = proof.get("public_title") or candidate.get("public_title")
    if bridge and context and title:
        hits = await bridge.related_readings(target, title, context.get("text"), limit=3)
        if hits:
            return ({**candidate, "reading_background": background(hits)},
                    {**checkpoint, "reading_refs": references(hits)})
    return candidate, checkpoint


async def account_reply_slice(self, lease, message, session_scope, authorize):
    from fat_fish.external_platform.bili_reply_candidates import (
        account_reply_notices, mention_admission_rejection, refresh_reply_actor,
        verify_account_notice,
    )

    service = self.autonomous_comments
    seed = lease.payload
    revision = seed["account_reply"]
    checkpoint = lease.checkpoint or {}
    proof = checkpoint.get("reply_proof")

    def next_notice(reason=None):
        remaining = checkpoint["notices"][1:]
        result = {"notices": remaining} if remaining else {"status": "done"}
        skips = checkpoint.get("skipped", {})
        if reason:
            skips = {**skips, reason: skips.get(reason, 0) + 1}
        if skips:
            result["skipped"] = skips
        return ReadSlice(result, resume_after=0 if remaining else None)

    def rejection():
        # The write claim checks the ledger atomically and cannot re-enter it.
        if not (authorize() and self.store.authorizes_effect(lease) and service.policy_revision() == revision):
            return "reply_not_authorized"
        if proof is not None:
            if not active_refs(self.reading_recall, proof.get("target"), checkpoint.get("reading_refs")):
                return "reply_not_authorized"
            bot = os.getenv("FFA_BILI_BOT_UID")
            candidate = proof["candidate"]
            if candidate.get("trigger") == "owned_post_comment" and (
                not bot or proof.get("author") != bot or not candidate.get("comment_id")
                or candidate.get("thread_root") != candidate["comment_id"]
            ):
                return "notification_unverified"
            reason = mention_admission_rejection(self.runtime(), self.store.path.with_name("ffa-external-policy.db"),
                                                 bot, proof)
            if reason:
                return reason
            if (checkpoint.get("mention_intent", {}).get("action") == "read"
                    and not self._mention_may_read(proof)):
                return "reply_not_authorized"
            if not service.target_allowed(proof["author"]):
                return "reply_not_authorized"
        return None

    def allowed():
        return rejection() is None

    async def may_reply():
        return await asyncio.to_thread(allowed)

    if not await asyncio.to_thread(
        lambda: authorize() and self.store.authorizes_effect(lease) and service.policy_revision() == revision
    ):
        return ReadSlice({"status": "revoked"})
    if proof is not None and (reason := await asyncio.to_thread(rejection)):
        return next_notice(reason)
    if "notices" not in checkpoint:
        delay = await asyncio.to_thread(self.store.account_reply_poll_delay, lease, seed["platform_account"])
        if delay is None:
            return ReadSlice({"status": "revoked"})
        if delay:
            return ReadSlice(checkpoint, resume_after=delay)
        rows = await account_reply_notices()
        rows = [row for row in rows if isinstance(row, dict) and type(row.get("time")) is int
                and row["time"] > seed["since"]]
        return ReadSlice({"notices": rows}, resume_after=0) if rows else ReadSlice({"status": "empty"})
    notices = checkpoint["notices"]
    if proof is None:
        options = {"include_context": True} if self.lookup_public_card is not None else {}
        proof = await verify_account_notice(notices[0], **options)
        if proof is None or proof["candidate"]["truncated"]:
            return next_notice("notification_unverified")
        if not await asyncio.to_thread(service.target_allowed, proof.get("author")):
            return next_notice("reply_not_authorized")
        await refresh_reply_actor(
            self.runtime(), self.store.path.with_name("ffa-external-policy.db"), os.getenv("FFA_BILI_BOT_UID"),
            proof, lambda: authorize() and self.store.authorizes_effect(lease) and service.policy_revision() == revision,
        )
        if reason := await asyncio.to_thread(rejection):
            return next_notice(reason)
        return ReadSlice({**checkpoint, "reply_proof": proof}, resume_after=0)
    candidate = proof["candidate"]
    if await asyncio.to_thread(service.reply_recorded, seed["principal"], proof["target"], candidate["comment_id"]):
        return next_notice("reply_already_recorded")
    if await asyncio.to_thread(service.revision) != revision:
        return ReadSlice({**checkpoint, "reason": "reply_waiting_reconciliation"}, resume_after=45)
    if checkpoint.get("reason") == "reply_waiting_reconciliation":
        checkpoint = {key: value for key, value in checkpoint.items() if key != "reason"}
    if (self.public_text is not None and "reply_text" in checkpoint and not checkpoint.get("chat_core_draft")):
        return next_notice("reply_proposal_superseded")
    coords = {name: proof[name] for name in ("oid", "comment_type")}
    target = proof["target"]
    intent = None
    direct_context = await self._direct_video_context(proof, target)
    if candidate.get("trigger") == "verified_mention" or direct_context:
        intent = self._read_mention_intent(checkpoint.get("mention_intent"), target)
        if intent is None:
            intent, reason = await classify_reply(
                self._classify_reply_mention, message, proof, may_reply, direct_video=direct_context,
            )
            if reason:
                return next_notice(reason)
            updated = {key: value for key, value in checkpoint.items() if key not in {"reply_context", "reply_text"}}
            return ReadSlice({**updated, "mention_intent": intent}, resume_after=0)
    if "reply_context" not in checkpoint:
        explicit_read = intent is not None and intent["action"] == "read"
        contextual_reply = candidate.get("trigger") in {"owned_post_comment", "direct_reply"}
        context = await collect_context(target, proof, intent, coords, authorize=may_reply,
                                        allow_fetch=allowed, lookup_public_card=self.lookup_public_card)
        if explicit_read or contextual_reply and self.lookup_public_card is not None:
            if not await may_reply():
                return next_notice("reply_not_authorized")
            if explicit_read and (not context or not context.get("text")):
                return next_notice((context or {}).get("reason", "mention_evidence_unavailable"))
        return ReadSlice({**checkpoint, "reply_context": context}, resume_after=0)
    if checkpoint.get("reply_text") is None:
        scope = SessionScope(session_scope.instance, session_scope.principal, session_scope.conversation,
                             lease.task_id + ":" + candidate["comment_id"])
        material = {**candidate, "context": checkpoint["reply_context"]}
        if intent == {"action": "ordinary"}:
            material["mention_reply_mode"] = "ordinary"
        if title := proof.get("public_title"):
            material["public_title"] = title
        material, checkpoint = await _reply_background(self.reading_recall, target, proof, material, checkpoint)
        run = getattr(self._public_writer(message), "suggest_reply", None)
        text = await run(scope, material, may_reply) if callable(run) else None
        if not await may_reply():
            return next_notice("reply_not_authorized")
        if not text:
            return next_notice("reply_proposal_unavailable")
        return ReadSlice(self._draft_checkpoint(checkpoint, reply_text=text), resume_after=0)
    options = ({"context": checkpoint["reply_context"], "lookup_public_card": self.lookup_public_card}
               if checkpoint["reply_context"] else {})
    result = await service.submit_reply(message, seed["principal"], target, coords, proof,
                                        checkpoint["reply_text"], revision, allowed, **options)
    if (result and result["state"] == "not_claimed" and await may_reply()
            and await asyncio.to_thread(service.revision) != revision):
        return ReadSlice({**checkpoint, "reason": "reply_waiting_reconciliation"}, resume_after=45)
    return next_notice("evidence_changed" if result and result.get("state") == "evidence_changed" else None)


def read_mention_intent(value, target):
    from fat_fish.external_platform.bili_reply_candidates import mention_intent

    reference = bilibili_read.resolve(target) if isinstance(target, str) else None
    if reference is not None and value == {"action": "ordinary"}:
        return value
    if reference is not None and isinstance(value, dict) and value.get("action") == "read":
        return mention_intent(value, reference.kind)
    return None


def mention_may_read(self, proof):
    from fat_fish.external_platform.bili_reply_candidates import mention_actor_allowed

    return mention_actor_allowed(self.runtime(), self.store.path.with_name("ffa-external-policy.db"),
                                 os.getenv("FFA_BILI_BOT_UID"), proof)


async def direct_video_context(self, proof, target):
    reference = bilibili_read.resolve(target) if isinstance(target, str) else None
    return (self.lookup_public_card is not None and reference is not None and reference.kind == "video"
            and proof["candidate"].get("trigger") == "direct_reply"
            and await asyncio.to_thread(self._mention_may_read, proof))


async def classify_reply_mention(self, message, proof, authorize):
    if not await authorize():
        return None, "reply_not_authorized"
    if not callable(self.mention_classifier):
        return None, "mention_classification_unavailable"
    try:
        value = await self.mention_classifier(message, proof)
    except (OSError, RuntimeError, TypeError, ValueError):
        value = None
    if not await authorize():
        return None, "reply_not_authorized"
    if value == {"action": "ignore"}:
        return None, "mention_not_read_request"
    intent = self._read_mention_intent(value, proof["target"])
    if intent and intent["action"] == "read" and not await asyncio.to_thread(self._mention_may_read, proof):
        return {"action": "ordinary"}, None
    return (intent, None) if intent else (None, "mention_classification_unavailable")


async def autonomous_reply_slice(self, lease, message, scope, authorize):
    from fat_fish.external_platform.bili_reply_candidates import (
        mention_admission_rejection, read_reply_candidates, refresh_reply_actor,
        verified_public_reply_source,
    )

    seed = lease.payload
    revision = seed["reply_auto_revision"]
    if seed.get("reply_watch") is not None:
        return ReadSlice({"status": "revoked"})
    service = self.autonomous_comments
    run = getattr(self._public_writer(message), "suggest_reply", None)
    checkpoint = lease.checkpoint or {}
    active_proof = checkpoint.get("proof")
    policy_db = self.store.path.with_name("ffa-external-policy.db")

    def peer_rejection(proof):
        return mention_admission_rejection(self.runtime(), policy_db, os.getenv("FFA_BILI_BOT_UID"), proof)

    def allowed_target(proof):
        return (proof["candidate"].get("trigger") != "verified_mention"
                or service.target_allowed(proof.get("author")))

    def allowed():
        if not (authorize() and self.store.authorizes_effect(lease)
                and active_refs(self.reading_recall, seed["target"], checkpoint.get("reading_refs"))):
            return False
        if active_proof is None:
            return True
        target = active_proof.get("target")
        return (peer_rejection(active_proof) is None
                and (checkpoint.get("mention_intent", {}).get("action") != "read"
                     or self._mention_may_read(active_proof))
                and (target is None or (target == seed["target"] and allowed_target(active_proof))))

    async def may_reply():
        return (service is not None and await asyncio.to_thread(allowed) and
                await asyncio.to_thread(service.revision) == revision)

    if not callable(run) or not await may_reply():
        return ReadSlice({"status": "revoked"})
    coords = seed["reply_candidates"]
    intent = None
    candidate = active_proof["candidate"] if active_proof is not None else None
    direct_context = active_proof is not None and await self._direct_video_context(active_proof, seed["target"])
    if candidate is not None and (candidate.get("trigger") == "verified_mention" or direct_context):
        if active_proof.get("target") == seed["target"]:
            intent = self._read_mention_intent(checkpoint.get("mention_intent"), seed["target"])
        if intent is None:
            if active_proof.get("target") is None:
                options = {"include_context": True} if self.lookup_public_card is not None else {}
                source = await verified_public_reply_source(seed["target"], **coords, **options)
                if source is None:
                    return ReadSlice({"status": "skipped", "reason": "mention_target_unverified"})
                active_proof = {**active_proof, **source}
            intent, reason = await classify_reply(
                self._classify_reply_mention, message, active_proof, may_reply, direct_video=direct_context,
            )
            if reason:
                return ReadSlice({"status": "skipped", "reason": reason})
            return ReadSlice({"proof": active_proof, "mention_intent": intent}, resume_after=0)
    if "proposal" in checkpoint:
        if self.public_text is not None and not checkpoint.get("chat_core_draft"):
            return ReadSlice({"status": "skipped", "reason": "reply_proposal_superseded"})
        options = ({"context": checkpoint["mention_context"], "lookup_public_card": self.lookup_public_card}
                   if checkpoint.get("mention_context") else {})
        result = await service.submit_reply(message, seed["principal"], seed["target"], coords,
                                            checkpoint["proof"], checkpoint["proposal"], revision, allowed, **options)
        return ReadSlice(result)
    if candidate is not None:
        if intent and intent["action"] == "read":
            if "mention_context" not in checkpoint:
                context = await collect_context(seed["target"], active_proof, intent, coords, authorize=may_reply,
                                                allow_fetch=allowed, lookup_public_card=self.lookup_public_card)
                if context is None or not await may_reply():
                    return ReadSlice({"status": "skipped", "reason": "mention_evidence_unavailable"})
                if not context.get("text"):
                    return ReadSlice({"status": "skipped", **context})
                return ReadSlice({**checkpoint, "mention_context": context}, resume_after=0)
            candidate = {**candidate, "context": checkpoint["mention_context"]}
        elif intent == {"action": "ordinary"} and candidate.get("trigger") == "verified_mention":
            candidate = {**candidate, "mention_reply_mode": "ordinary"}
        elif self.lookup_public_card is not None and candidate.get("trigger") in {"owned_post_comment", "direct_reply"}:
            if "mention_context" not in checkpoint:
                context = await collect_context(seed["target"], active_proof, None, coords, authorize=may_reply,
                                                allow_fetch=allowed, lookup_public_card=self.lookup_public_card)
                return ReadSlice({**checkpoint, "mention_context": context}, resume_after=0)
            if checkpoint["mention_context"] is not None:
                candidate = {**candidate, "context": checkpoint["mention_context"]}
        candidate, checkpoint = await _reply_background(
            self.reading_recall, seed["target"], active_proof, candidate, checkpoint)
        proposal = await run(scope, candidate, may_reply)
        if not proposal or not await may_reply():
            return ReadSlice({"status": "skipped"})
        return ReadSlice(self._draft_checkpoint(checkpoint, proposal=proposal), resume_after=0)
    if not await may_reply():
        return ReadSlice({"status": "revoked"})
    observed = await read_reply_candidates(seed["target"], **coords, include_proof=True)
    if not await may_reply():
        return ReadSlice({"status": "revoked"})
    skipped = {}
    for proof in observed.get("proofs", ()):
        candidate = proof["candidate"]
        if candidate["truncated"]:
            continue
        await refresh_reply_actor(self.runtime(), policy_db, os.getenv("FFA_BILI_BOT_UID"), proof, allowed)
        if reason := await asyncio.to_thread(peer_rejection, proof):
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        if candidate.get("trigger") == "verified_mention":
            options = {"include_context": True} if self.lookup_public_card is not None else {}
            source = await verified_public_reply_source(seed["target"], **coords, **options)
            if not await may_reply():
                return ReadSlice({"status": "revoked"})
            if source is None:
                skipped["mention_target_unverified"] = skipped.get("mention_target_unverified", 0) + 1
                continue
            proof = {**proof, **source}
            if not await asyncio.to_thread(allowed_target, proof):
                skipped["reply_not_authorized"] = skipped.get("reply_not_authorized", 0) + 1
                continue
        return ReadSlice({"proof": proof}, resume_after=0)
    status = "skipped" if observed["status"] == "sampled" else observed["status"]
    return ReadSlice({"status": status, **({"skipped": skipped} if skipped else {})}, failed=status == "unavailable")
