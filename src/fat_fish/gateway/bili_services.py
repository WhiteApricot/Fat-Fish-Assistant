"""Composition of the Bilibili queue and its collaborators."""
import asyncio
import logging
import os

from fat_fish.communication.model import ChatKind


logger = logging.getLogger(__name__)



def start_external_reads(self):
    from fat_fish.tasks.owner_reads import OwnerReadTasks

    if self._stopping or os.getenv("FFA_BILI_RUNTIME_DISABLED") == "1":
        raise PermissionError("External platform runtime is disabled")
    if self._external_reads is None:
        from fat_fish.external_platform.autonomous_comments import AutonomousComments
        from fat_fish.external_platform.autonomous_favorites import AutonomousFavorites
        from fat_fish.external_platform.autonomous_likes import AutonomousLikes
        from fat_fish.external_platform.bili_public_text import ChatCoreBiliPublicText
        from fat_fish.external_platform.bili_reply_candidates import classify_reply_mention
        from fat_fish.external_platform.dsh_launcher import configured_dsh
        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.persona.persona_reply import public_default_voice
        from fat_fish.tasks.recommendations import ScheduledRecommendations

        summarizer = self._external_summarizer
        if summarizer is None:
            try:
                summarizer = configured_dsh(scratch_root=self.path.parent.resolve(),
                                            public_voice=lambda: public_default_voice(self.context))
            except ValueError:
                logger.warning("FFA DSH launcher configuration is invalid")

        async def publication_experiences():
            await self._recover_bili_discovery()
            ledger = await asyncio.to_thread(PublicationStore, operations)
            await self._recover_bili_publication_readback(ledger)
            await asyncio.to_thread(ledger.expire_image_assets)
            await self.memory_bridge.flush_publication_experiences(operations)

        async def classify_mention(message, proof):
            room = message.conversation
            if room.kind is not ChatKind.PRIVATE:
                return None
            origin = f"{room.provider.instance}:FriendMessage:{room.thread}"
            return await classify_reply_mention(self.context, origin, proof)

        def public_text(message):
            room = message.conversation
            kind = "FriendMessage" if room.kind is ChatKind.PRIVATE else "GroupMessage"
            origin = f"{room.provider.instance}:{kind}:{room.thread}"
            platform = "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform
            return ChatCoreBiliPublicText(self.context, origin, platform)

        operations = self.path.with_name("ffa-external-operations.db")
        interaction_settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
        comments = AutonomousComments(operations, interaction_settings, runtime=self.communication)
        likes = AutonomousLikes(operations, interaction_settings)
        favorites = AutonomousFavorites(operations, interaction_settings)
        manager = getattr(getattr(self, "context", None), "provider_manager", None)
        tasks = OwnerReadTasks(self.path.with_name("ffa-external-reads.db"),
                                              self.communication, self.chat_settings.read,
                                              summarizer=summarizer,
                                              memory_handoff=self.memory_bridge.exploration_completed,
                                              reading_recall=self.memory_bridge,
                                              maintenance=publication_experiences, autonomous_comments=comments,
                                              autonomous_likes=likes, autonomous_favorites=favorites,
                                              vision_provider=getattr(manager, "get_provider_by_id", None),
                                              dm_revision=self._bili_read_dm_revision,
                                              learn_interests=self.chat_settings.learn_assistant_interests,
                                              card_indexed=self.memory_bridge.card_indexed,
                                              lookup_public_card=self.memory_bridge.public_bili_card,
                                              mention_classifier=classify_mention,
                                              public_text=public_text,
                                              card_requester=lambda rt, msg, actor: self._share_actor(rt, msg, actor).role.value
                                              in {"owner", "admitted"})
        PublicationStore(operations).prepare_automatic_comments(tasks.store.path)
        self.memory_bridge.requested_card = tasks.requested_card
        tasks.daily_summary = self._daily_summaries(tasks)
        tasks.recommendations = ScheduledRecommendations(
            tasks, self.memory_bridge,
            lambda runtime, message, principal: not self._stopping
            and self._share_actor(runtime, message, principal).may_recommend,
            dispatch_external=self._dispatch_scheduled_bili_share,
        )
        self._external_reads = tasks
    self._external_reads.scheduler.start()
    return self._external_reads


def daily_summaries(self, tasks):
    from fat_fish.external_platform.bili_dynamic_post import public_write_gap_seconds
    from fat_fish.external_platform.publication import PublicationStore
    from fat_fish.tasks.daily_summaries import DailySummaries

    if os.getenv("FFA_BILI_ENABLE_TEXT_PUBLICATION") != "1":
        return None
    ledger = PublicationStore(self.path.with_name("ffa-external-operations.db"))

    def owner():
        directory = self.communication().identities
        account = directory.owner_account()
        return directory.principal_id(account) if account is not None else None

    def authorized(principal, schedule):
        seed = {"room": schedule["room"], "sender": schedule["sender"], "message": "daily-summary"}
        return (not self._stopping and tasks.authorized(tasks._source_message(seed), principal, require_web=False)
                and os.getenv("FFA_BILI_ENABLE_TEXT_PUBLICATION") == "1")

    async def draft(schedule, scope, readings):
        from fat_fish.gateway.publication_request import generate_daily_reflection

        seed = {"room": schedule["room"], "sender": schedule["sender"], "message": "daily-summary"}
        room = tasks._source_message(seed).conversation
        origin = f"{room.provider.instance}:FriendMessage:{room.thread}"
        platform = "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform
        return await generate_daily_reflection(self.context, origin, scope, readings, platform=platform)

    return DailySummaries(tasks.store, ledger, bot=lambda: os.getenv("FFA_BILI_BOT_UID"),
                          owner=owner, authorize=authorized, memory=self.memory_bridge, draft=draft,
                          publication=lambda: self._bili_text_publication(ledger, for_send=True, owner=owner()),
                          write_gap_seconds=lambda: public_write_gap_seconds(
                              os.getenv("FFA_BILI_WHALE_PROFILE_DIR")))
