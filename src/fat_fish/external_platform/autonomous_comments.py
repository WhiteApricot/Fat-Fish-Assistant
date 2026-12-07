"""Turn a single authorized public exploration proposal into a bounded Core operation."""

import asyncio
from hashlib import sha256
import os
from pathlib import Path
import re

from fat_fish.communication.model import key
from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher
from fat_fish.external_platform.bili_reply_candidates import revalidate_reply_candidate
from fat_fish.external_platform.comment_publication import CommentPublication
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.memory.experience import sensitive_information


class AutonomousComments:
    def __init__(self, operations, settings):
        self.operations = operations
        self.settings = settings

    def _enabled_revision(self):
        if os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") != "1":
            return None
        policy = self.settings.apply(Admission(authenticated=False))
        return policy.revision if policy.enabled else None

    def revision(self):
        current = self._enabled_revision()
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

    async def submit(self, message, principal, task_id, evidence, text, revision, authorize):
        if (evidence.get("origin") != "bot_exploration" or evidence.get("status") != "complete"
                or evidence.get("authentication") != "anonymous" or not isinstance(text, str)):
            return {"state": "insufficient_evidence"}
        body = self._proposal(text)
        if body is None:
            return {"state": "invalid_proposal"}

        target = evidence.get("source", {}).get("url")
        reference = resolve(target) if isinstance(target, str) else None
        coords = evidence.get("metadata", {}).get("comment_target") or {}
        if reference is None or reference.url != target or reference.kind != "dynamic" or not isinstance(coords, dict):
            return {"state": "unsupported_target"}
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        bot = os.getenv("FFA_BILI_BOT_UID") or ""
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            return {"state": "platform_unavailable"}

        def still_authorized():
            return (os.getenv("FFA_BILI_BOT_UID") == bot and authorize() and self._enabled_revision() == revision)

        if not await asyncio.to_thread(still_authorized):
            return {"state": "revoked"}
        try:
            intent = CommentIntent(reference.url, coords.get("oid"), coords.get("type"), body)
            publisher = WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot)
        except ValueError:
            return {"state": "unsupported_target"}
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        service = CommentPublication(ledger, publisher)
        operation = sha256(key("bot-comment", bot, task_id, reference.url).encode()).hexdigest()
        origin = key(message.conversation.storage_key, message.sender.subject)
        return await service.dispatch_autonomous(principal, operation, intent, revision=revision,
                                                 experience_origin=origin, authorize=still_authorized)

    async def submit_reply(self, message, principal, target, coords, proof, text, revision, authorize):
        body = self._proposal(text)
        if body is None:
            return {"state": "invalid_proposal"}
        candidate = proof["candidate"]
        notice = proof["notice"]
        if candidate["trigger"] not in {"verified_mention", "direct_reply"}:
            return {"state": "insufficient_evidence"}
        bot = os.getenv("FFA_BILI_BOT_UID") or ""

        def still_authorized():
            return (os.getenv("FFA_BILI_BOT_UID") == bot and authorize() and self._enabled_revision() == revision)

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
        if not await revalidate_reply_candidate(publisher, original, proof):
            return {"state": "evidence_changed"}
        operation = sha256(key("bot-reply", bot, target, intent.parent).encode()).hexdigest()
        actor = sha256(key("bot-reply-actor", bot, notice["author"]).encode()).hexdigest()
        origin = key(message.conversation.storage_key, message.sender.subject)
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        service = CommentPublication(ledger, publisher)
        return await service.dispatch_autonomous(principal, operation, intent, revision=revision,
                                                 experience_origin=origin, authorize=still_authorized, reply_actor=actor)
