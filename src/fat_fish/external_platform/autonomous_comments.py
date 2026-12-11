"""Turn a single authorized public exploration proposal into a bounded Core operation."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from fat_fish.communication.model import key
from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher
from fat_fish.external_platform.bili_access import BiliRole
from fat_fish.external_platform.bili_card_evidence import evidence_versions
from fat_fish.external_platform.bili_reply_candidates import public_reply_actor, reply_context_current, revalidate_reply_candidate
from fat_fish.external_platform.comment_publication import CommentPublication
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.integrations.bilibili_read import read_target, resolve
from fat_fish.memory.experience import sensitive_information


def public_video_commentable(evidence):
    return (evidence.get("status") == "complete" and evidence.get("authentication") == "anonymous"
            and evidence.get("reading_mode") == "public_subtitles"
            and evidence.get("summary", {}).get("status") == "generated"
            and evidence.get("source", {}).get("kind") == "video"
            and CommentIntent._id(evidence.get("metadata", {}).get("aid")))


class AutonomousComments:
    def __init__(self, operations, settings, *, runtime=None):
        self.operations = operations
        self.settings = settings
        self.runtime = runtime

    def mode(self):
        return self.settings.apply(Admission(authenticated=False)).mode

    def target_allowed(self, author):
        mode = self.mode()
        return mode == "full" or (mode == "restricted" and CommentIntent._id(author)
                                  and (author == os.getenv("FFA_BILI_BOT_UID")
                                       or author in self.settings.replies()["authors"]))


    def policy_revision(self):
        """Recheck the active policy without touching the publication ledger."""
        if os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") != "1":
            return None
        policy = self.settings.apply(Admission(authenticated=False))
        return policy.revision if policy.enabled else None

    def revision(self):
        current = self.policy_revision()
        bot = os.getenv("FFA_BILI_BOT_UID")
        if (current is None or not bot or
                (self.operations.is_file() and PublicationStore(self.operations).has_unresolved_comments(bot))):
            return None
        return current

    @staticmethod
    def _proposal(text):
        if not isinstance(text, str):
            return None
        body = text.strip()
        if (not 6 <= len(body) <= 120 or sensitive_information(body) or
                re.search(r"[@＠]|https?://|[\r\n\x00-\x1f]", body, re.IGNORECASE)):
            return None
        return body

    async def submit(self, message, principal, task_id, evidence, text, revision, authorize, *, verify_evidence=None):
        if (evidence.get("origin") not in {"bot_exploration", "requested_card"} or evidence.get("status") != "complete"
                or evidence.get("authentication") != "anonymous" or evidence.get("reading_mode") == "public_visual_main"
                or not isinstance(text, str)):
            return {"state": "insufficient_evidence"}
        body = self._proposal(text)
        if body is None:
            return {"state": "invalid_proposal"}

        target = evidence.get("source", {}).get("url")
        reference = resolve(target) if isinstance(target, str) else None
        if reference is None or reference.url != target:
            return {"state": "unsupported_target"}
        metadata = evidence.get("metadata", {})
        if reference.kind == "video" and (public_video_commentable(evidence) or evidence.get("origin") == "requested_card"):
            coords = {"oid": metadata["aid"], "type": 1}
        elif reference.kind == "dynamic" and isinstance(metadata.get("comment_target"), dict):
            coords = metadata["comment_target"]
        else:
            return {"state": "unsupported_target"}
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        bot = os.getenv("FFA_BILI_BOT_UID") or ""
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            return {"state": "platform_unavailable"}

        author = metadata.get("author_id")

        def still_authorized():
            return (os.getenv("FFA_BILI_BOT_UID") == bot and authorize()
                    and self.policy_revision() == revision and self.target_allowed(author))

        if not await asyncio.to_thread(still_authorized):
            return {"state": "revoked"}
        fresh = json.loads(await read_target(target, public_only=True))
        current = fresh.get("metadata", {})
        fields = ("aid", "parts", "part_count", "duration_seconds") if reference.kind == "video" else ("comment_target",)
        if (fresh.get("authentication") != "anonymous" or fresh.get("source", {}).get("url") != reference.url
                or current.get("author_id") != author
                or any(current.get(field) != metadata.get(field) for field in fields)):
            return {"state": "evidence_changed"}
        if reference.kind == "dynamic":
            original_body = next(iter(evidence_versions(reference, evidence)), None)
            if original_body is not None:
                current_body = next(iter(evidence_versions(reference, fresh)), None)
                if current_body is None or current_body["version"] != original_body["version"]:
                    return {"state": "evidence_changed"}
        if not await asyncio.to_thread(still_authorized):
            return {"state": "revoked"}
        try:
            intent = CommentIntent(reference.url, coords.get("oid"), coords.get("type"), body)
            publisher = WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot)
        except ValueError:
            return {"state": "unsupported_target"}
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        service = CommentPublication(ledger, publisher)
        if verify_evidence is not None and not await verify_evidence():
            return {"state": "revoked"}
        operation = sha256(key("bot-comment", bot, reference.url).encode()).hexdigest()
        origin = key(message.conversation.storage_key, message.sender.subject)
        return await service.dispatch_autonomous(principal, operation, intent, revision=revision,
                                                 experience_origin=origin, authorize=still_authorized,
                                                 card_effect=verify_evidence is not None)

    def reply_recorded(self, principal, target, comment):
        if not self.operations.is_file():
            return False
        bot = os.getenv("FFA_BILI_BOT_UID") or ""
        operation = sha256(key("bot-reply", bot, target, comment).encode()).hexdigest()
        return PublicationStore(self.operations).operation_kind(principal, operation) == "bilibili_comment"

    async def submit_reply(self, message, principal, target, coords, proof, text, revision, authorize, *,
                           context=None, lookup_public_card=None):
        body = self._proposal(text)
        if body is None:
            return {"state": "invalid_proposal"}
        candidate = proof["candidate"]
        notice = proof["notice"]
        trigger = candidate["trigger"]
        if trigger not in {"verified_mention", "direct_reply", "owned_post_comment"}:
            return {"state": "insufficient_evidence"}
        bot = os.getenv("FFA_BILI_BOT_UID") or ""
        if trigger == "owned_post_comment" and (
            not bot or proof.get("author") != bot or not CommentIntent._id(notice.get("author"))
            or notice["author"] == bot or not CommentIntent._id(candidate.get("comment_id"))
            or candidate.get("thread_root") != candidate["comment_id"]
            or (proof.get("target"), proof.get("oid"), proof.get("comment_type"))
            != (target, coords["oid"], coords["comment_type"])
        ):
            return {"state": "insufficient_evidence"}

        def current_actor():
            runtime = self.runtime() if self.runtime is not None else None
            return public_reply_actor(runtime, self.settings.path, bot, proof)

        actor_state = await asyncio.to_thread(current_actor)
        if actor_state is None or actor_state["revoked"]:
            return {"state": "revoked"}
        role = actor_state["role"]

        def still_authorized():
            return (os.getenv("FFA_BILI_BOT_UID") == bot and authorize() and self.policy_revision() == revision
                    and (current := current_actor()) is not None and not current["revoked"] and current["role"] == role)

        if not await asyncio.to_thread(still_authorized):
            return {"state": "revoked"}
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            return {"state": "platform_unavailable"}
        try:
            intent = CommentIntent(target, coords["oid"], coords["comment_type"], body,
                                   candidate["thread_root"], candidate["comment_id"])
            publisher = WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot)
        except ValueError:
            return {"state": "unsupported_target"}
        original = CommentIntent(target, intent.oid, intent.comment_type, "read-only")
        fresh = None
        limited = self.mode() != "full"
        if limited or (trigger == "owned_post_comment" and context):
            fresh = json.loads(await read_target(target, public_only=True))
            author = fresh.get("metadata", {}).get("author_id")
            if (fresh.get("authentication") != "anonymous"
                    or (limited and not await asyncio.to_thread(self.target_allowed, author))):
                return {"state": "revoked"}
        checks = {"public_source": fresh} if fresh is not None and trigger == "owned_post_comment" else {}
        if not await revalidate_reply_candidate(publisher, original, proof, **checks):
            return {"state": "evidence_changed"}
        if not await reply_context_current(target, context, lookup_public_card, public_source=fresh,
                                           proof=proof, authorize=still_authorized):
            return {"state": "evidence_changed"}
        if not await asyncio.to_thread(still_authorized):
            return {"state": "revoked"}
        operation = sha256(key("bot-reply", bot, target, intent.parent).encode()).hexdigest()
        actor = sha256(key("bot-reply-actor", bot, notice["author"]).encode()).hexdigest()
        limits = await asyncio.to_thread(self.settings.replies)
        limit = None
        if role == BiliRole.STRANGER:
            limit = limits["stranger_replies_per_7d"]
        elif role == BiliRole.ASSISTANT_USER:
            limit = limits["assistant_user_replies_per_7d"]
        origin = key(message.conversation.storage_key, message.sender.subject)
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        service = CommentPublication(ledger, publisher)
        return await service.dispatch_autonomous(principal, operation, intent, revision=revision,
                                                 experience_origin=origin, authorize=still_authorized, reply_actor=actor, stranger_limit=limit)
