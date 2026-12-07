"""Core policy for model-proposed likes on completely read public dynamics."""

import asyncio
from hashlib import sha256
import os
import re

from fat_fish.communication.model import key
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.video_interaction_publication import (
    DynamicLikeIntent, VideoInteractionPublication, WhaleDynamicLikePublisher, public_dynamic_fingerprint,
)
from fat_fish.memory.experience import sensitive_information


class AutonomousLikes:
    kind = "bilibili_dynamic_like"

    def __init__(self, operations, settings):
        self.operations = operations
        self.settings = settings

    @staticmethod
    def intent(evidence):
        if evidence.get("origin") != "bot_exploration":
            return None
        digest = public_dynamic_fingerprint(evidence)
        if digest is None:
            return None
        source = evidence.get("source", {})
        try:
            return DynamicLikeIntent(source.get("url"), source.get("native_id"), digest)
        except ValueError:
            return None

    def _revision(self):
        if os.getenv("FFA_BILI_ENABLE_LIKE_PUBLICATION") != "1":
            return None
        policy = self.settings.apply(Admission(authenticated=False))
        return policy.revision if policy.enabled else None

    def revision(self, owner, evidence):
        bot = os.getenv("FFA_BILI_BOT_UID")
        revision = self._revision()
        if revision is None or not CommentIntent._id(bot) or self.intent(evidence) is None:
            return None
        if self.operations.is_file() and PublicationStore(self.operations).unresolved_video_interaction(
            owner, bot, self.kind, None,
        ):
            return None
        return revision

    async def submit(self, owner, task_id, evidence, reason, revision, authorize):
        intent = self.intent(evidence)
        if intent is None:
            return {"status": "insufficient_evidence"}
        if (not isinstance(reason, str) or not 6 <= len(reason.strip()) <= 120 or sensitive_information(reason)
                or re.search(r"[@＠]|https?://|[\x00-\x1f\x7f]", reason, re.IGNORECASE)):
            return {"status": "invalid_proposal"}
        bot = os.getenv("FFA_BILI_BOT_UID")

        def still_authorized():
            return (os.getenv("FFA_BILI_BOT_UID") == bot and authorize() and self._revision() == revision)

        if not await asyncio.to_thread(still_authorized):
            return {"status": "revoked"}
        try:
            publisher = WhaleDynamicLikePublisher(os.getenv("FFA_BILI_WHALE_CLI") or "",
                                                  os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot)
        except ValueError:
            return {"status": "platform_unavailable"}
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        operation = sha256(key("bot-dynamic-like", bot, intent.dynamic_id, task_id).encode()).hexdigest()
        return await VideoInteractionPublication(ledger, publisher, self.kind).add(
            owner, operation, intent, authorize=still_authorized,
        )
