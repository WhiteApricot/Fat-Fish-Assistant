"""Offer an autonomous private favorite only after a complete public video read."""

import asyncio
from hashlib import sha256
import json
import os

from fat_fish.communication.model import key
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.policy import Admission
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.video_interaction_publication import (
    FavoriteIntent, VideoInteractionPublication, WhaleFavoritePublisher,
)
from fat_fish.integrations.bilibili_read import read_target


class AutonomousFavorites:
    kind = "bilibili_favorite"

    def __init__(self, operations, settings):
        self.operations = operations
        self.settings = settings

    @staticmethod
    def target(evidence):
        text = evidence.get("text")
        if (evidence.get("origin") != "bot_exploration" or evidence.get("status") != "complete"
                or evidence.get("authentication") != "anonymous" or not isinstance(text, str) or not text.strip()):
            return None
        source = evidence.get("source", {})
        url = source.get("url")
        aid = evidence.get("metadata", {}).get("aid")
        if source.get("kind") != "video" or not isinstance(url, str) or not CommentIntent._id(aid):
            return None
        return url, aid

    def _scope(self):
        bot = os.getenv("FFA_BILI_BOT_UID")
        folder = os.getenv("FFA_BILI_FAVORITE_FOLDER_ID")
        if (os.getenv("FFA_BILI_ENABLE_FAVORITE_PUBLICATION") != "1" or not CommentIntent._id(bot)
                or not CommentIntent._id(folder)):
            return None
        policy = self.settings.apply(Admission(authenticated=False))
        return {"account": bot, "folder": folder, "policy": policy.revision} if policy.enabled else None

    def revision(self, owner, evidence):
        scope = self._scope()
        if scope is None or self.target(evidence) is None:
            return None
        if self.operations.is_file() and PublicationStore(self.operations).unresolved_video_interaction(
            owner, scope["account"], self.kind, scope["folder"],
        ):
            return None
        return scope

    async def submit(self, owner, task_id, evidence, reason, revision, authorize):
        target = self.target(evidence)
        if target is None:
            return {"status": "insufficient_evidence"}

        def still_authorized():
            return authorize() and self._scope() == revision

        if not await asyncio.to_thread(still_authorized):
            return {"status": "revoked"}
        try:
            if not isinstance(reason, str) or any(char in reason for char in ("@", "＠", "://")):
                raise ValueError("Unverified public reason")
            intent = FavoriteIntent(*target, revision["folder"], reason.strip())
        except ValueError:
            return {"status": "invalid_proposal"}
        try:
            verified = json.loads(await read_target(intent.target, public_only=True))
            if (verified.get("status") not in {"partial", "complete"} or verified.get("authentication") != "anonymous"
                    or verified.get("source", {}).get("url") != intent.target
                    or verified.get("metadata", {}).get("aid") != intent.aid):
                return {"status": "public_target_unverified"}
            if not await asyncio.to_thread(still_authorized):
                return {"status": "revoked"}
            publisher = WhaleFavoritePublisher(os.getenv("FFA_BILI_WHALE_CLI") or "",
                                              os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", revision["account"])
        except (OSError, ValueError):
            return {"status": "platform_unavailable"}
        ledger = await asyncio.to_thread(PublicationStore, self.operations)
        operation = sha256(key("bot-video-favorite", revision["account"], intent.aid, task_id).encode()).hexdigest()
        return await VideoInteractionPublication(ledger, publisher, self.kind).add(
            owner, operation, intent, authorize=still_authorized,
        )
