"""Owner-initiated Bilibili reads using the durable task queue."""

import asyncio
from datetime import datetime
import json
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId, key
from fat_fish.core.identity import Role
from fat_fish.external_platform.authorization_expiry import parse_expiry
from fat_fish.external_platform.dsh_evidence import permits_summary_evidence
from fat_fish.integrations import bilibili_read
from fat_fish.external_platform.dsh_sessions import SessionScope
from fat_fish.external_platform.bili_search import (
    MAX_SEARCH_PAGE, RETRYABLE_SEARCH_ERRORS, public_query, related_videos, search_videos,
)
from fat_fish.persona.chat_settings import ChatSettings, feature_enabled
from fat_fish.tasks import bili_engagement, bili_exploration, bili_reply_tasks
from fat_fish.tasks.activity_window import due_slot, validate_window
from fat_fish.tasks.executor import ReadExecutor, ReadSlice
from fat_fish.tasks.scheduler import ReadScheduler
from fat_fish.tasks.store import (
    DEFAULT_ASSISTANT_EXPLORATION_ROUNDS, DEFAULT_EXPLORATION_ROUNDS, DEFAULT_EXPLORATION_VIDEOS,
    MAX_EXPLORATION_VIDEOS, TaskStore,
)




class ExplorationAlreadyRead(ValueError):
    """The selected content already has a reading or an exploration in progress."""


class OwnerReadTasks:
    def __init__(self, path, runtime, settings, *, summarizer=None, memory_handoff=None, maintenance=None,
                 autonomous_comments=None, autonomous_likes=None, autonomous_favorites=None, vision_provider=None,
                 dm_revision=None, learn_interests=None, card_indexed=None, card_requester=None,
                 mention_classifier=None, public_text=None, lookup_public_card=None, reading_recall=None):
        from fat_fish.external_platform.bili_media_windows import read_task_budget

        self.store = TaskStore(path)
        self.runtime = runtime
        self.settings = settings
        self.vision_provider = vision_provider
        self.dm_revision = dm_revision
        self.learn_interests = learn_interests
        self.card_indexed = card_indexed
        self.card_requester = card_requester
        self.mention_classifier = mention_classifier
        self.lookup_public_card = lookup_public_card
        self.public_text = public_text
        self.next_account_reply_check = 0
        self.summarizer = summarizer
        self.memory_handoff = memory_handoff
        self.reading_recall = reading_recall
        self.daily_summary = None
        self.recommendations = None
        self.autonomous_comments = autonomous_comments
        self.autonomous_likes = autonomous_likes
        self.autonomous_favorites = autonomous_favorites
        prepare_runtime = getattr(summarizer, "prepare_runtime", None)
        wsl_timing = getattr(summarizer, "wsl_timing", None)
        budgets = {}
        if wsl_timing is not None:
            budgets.update(readiness_timeout=wsl_timing.readiness, wsl_timing=wsl_timing,
                           needs_dsh=lambda seed, checkpoint: self._slice_uses_dsh(
                               seed, checkpoint, public_text=self.public_text is not None))
        self.scheduler = ReadScheduler(
            ReadExecutor(self.store, self._slice, timeout=45, prepare_runtime=prepare_runtime,
                         media_budget=read_task_budget, **budgets),
            enqueue_due=self.enqueue_due, maintenance=maintenance,
        )

    @staticmethod
    def _slice_uses_dsh(seed, checkpoint, *, public_text=False):
        if not checkpoint:
            return False
        exploration = seed.get("exploration")
        chooses_candidate = (exploration is not None and exploration.get("kind") != "owner"
                             and "readable_candidates" in checkpoint)
        if public_text:
            return "summary_evidence" in checkpoint or chooses_candidate
        if "account_reply" in seed:
            if "reply_proof" not in checkpoint or "reply_context" not in checkpoint or "reply_text" in checkpoint:
                return False
            candidate = checkpoint["reply_proof"].get("candidate", {})
            return candidate.get("trigger") != "verified_mention" or "mention_intent" in checkpoint
        if "reply_auto_revision" in seed:
            if "proof" not in checkpoint or "proposal" in checkpoint:
                return False
            candidate = checkpoint["proof"].get("candidate", {})
            return candidate.get("trigger") != "verified_mention" or (
                "mention_intent" in checkpoint and "mention_context" in checkpoint)
        if "exploration" in seed and "engagement_evidence" in checkpoint:
            return not checkpoint.get("engagement_proposal")
        return "summary_evidence" in checkpoint or "suggest_comment" in checkpoint or chooses_candidate

    @property
    def exploration_configured(self):
        return callable(getattr(self.summarizer, "choose", None))

    def _public_writer(self, message):
        return self.public_text(message) if self.public_text is not None else self.summarizer

    def _draft_checkpoint(self, checkpoint, **draft):
        if self.public_text is not None:
            draft["chat_core_draft"] = True
        return {**checkpoint, **draft}

    @staticmethod
    def namespace(message, principal):
        return key(message.conversation.storage_key, principal)

    @staticmethod
    def _platform_account():
        return key("bilibili", os.getenv("FFA_BILI_BOT_UID") or "")

    def _account_current(self, seed):
        expected = seed.get("platform_account")
        if expected is None:
            # Older exploration and daily publications already persisted their Bot UID.
            old_bot = seed.get("exploration", {}).get("bot") or seed.get("daily_summary", {}).get("account")
            if isinstance(old_bot, str) and old_bot:
                expected = key("bilibili", old_bot)
        return expected is not None and expected == self._platform_account()

    def authorized(self, message, principal, *, require_web=True):
        room = message.conversation
        if room.kind is not ChatKind.PRIVATE:
            return False
        runtime = self.runtime()
        if room.provider.platform == "bilibili" and self.dm_revision is not None:
            with runtime.identities.verified_native_scope(
                message.sender, room, lambda: self.dm_revision(message, principal) is not None
            ):
                current = runtime.authorize(message)
        else:
            current = runtime.authorize(message)
        return (current is not None and current.role == Role.OWNER and current.principal_id == principal
                and (not require_web or feature_enabled(self.settings(), "webresearch", principal)))

    def submit(self, message, principal, target):
        reference = bilibili_read.resolve(target)
        if reference is None:
            raise ValueError("Unsupported Bilibili target")
        if not self.authorized(message, principal):
            raise PermissionError("Owner external reading is disabled")
        if message.conversation.provider.platform == "bilibili":
            revision = self.dm_revision(message, principal) if self.dm_revision else None
            if revision is None:
                raise PermissionError("Bilibili private read is disabled")
            return self._enqueue(message, principal, reference.url, priority=1,
                                 discovery_origin=f"dm:{revision}", dm_revision=revision)
        return self._enqueue(message, principal, reference.url)

    def _requested_card_authorized(self, message, principal):
        if self.card_requester is None:
            return self.authorized(message, principal)
        room = message.conversation
        scope = principal if room.kind is ChatKind.PRIVATE else room.storage_key
        return (feature_enabled(self.settings(), "webresearch", scope)
                and self.card_requester(self.runtime(), message, principal))

    async def _learn_from_reading(self, evidence, allowed):
        from fat_fish.integrations.bili_chat_video import public_interest_tags

        bot = os.getenv("FFA_BILI_BOT_UID")
        source = evidence.get("source", {}).get("url")
        if (self.learn_interests is None or not bot or not source or not await asyncio.to_thread(allowed)
                or not ChatSettings.assistant_learning_enabled(await asyncio.to_thread(self.settings))):
            return
        topics = await public_interest_tags(evidence)
        if topics:
            await asyncio.to_thread(self.learn_interests, source, topics, authorize=allowed)

    async def requested_card(self, message, principal, target, receipt):
        service = self.autonomous_comments
        reference = bilibili_read.resolve(target)
        if (service is None or reference is None or reference.kind not in {"video", "dynamic"}
                or not await asyncio.to_thread(self._requested_card_authorized, message, principal)):
            return
        revision = await asyncio.to_thread(service.revision)
        learning = self.learn_interests is not None and ChatSettings.assistant_learning_enabled(
            await asyncio.to_thread(self.settings))
        if revision is None and not learning:
            return
        await asyncio.to_thread(self.store.submit, self.namespace(message, principal),
            key("bili-card-comment", receipt), {
                "room": message.conversation.storage_key, "sender": message.sender.subject,
                "message": message.message_id, "principal": principal, "target": reference.url,
                "platform_account": self._platform_account(), "card_comment": receipt,
                "comment_revision": revision, "learn_interest": learning,
            }, priority=3, expires=self.store.clock() + 450)
        self.scheduler.notify()

    def submit_search(self, message, principal, query, *, discovery_origin=None):
        if not self.authorized(message, principal):
            raise PermissionError("Owner external search is disabled")
        return self._enqueue(message, principal, None, search=public_query(query), discovery_origin=discovery_origin)

    def latest_discovery(self, message, principal, *, require_web=True):
        if not self.authorized(message, principal, require_web=require_web):
            raise PermissionError("Owner external search is disabled")
        snapshot = self.store.latest_discovery(self.namespace(message, principal))
        return snapshot if snapshot and self._account_current(snapshot["seed"]) else None

    def submit_next_search(self, message, principal, *, expected_task=None, discovery_origin=None):
        previous = self.latest_discovery(message, principal)
        if (not previous or (expected_task is not None and previous["id"] != expected_task)
                or previous["state"] != "succeeded" or not previous["result"]
                or previous["result"].get("status") != "candidates"):
            raise ValueError("No completed candidate page")
        seed = previous["seed"]
        page = seed.get("search_page", 1)
        if type(page) is not int or not 1 <= page < MAX_SEARCH_PAGE:
            raise ValueError("No further search pages")
        return self._enqueue(message, principal, None, search=public_query(seed["search"]), search_page=page + 1,
                             discovery_origin=discovery_origin)

    def submit_search_retry(self, message, principal, *, expected_task, discovery_origin=None):
        previous = self.latest_discovery(message, principal)
        if not previous or previous["id"] != expected_task or previous["state"] != "failed":
            raise ValueError("No matching failed search")
        seed = previous["seed"]
        page = seed.get("search_page", 1)
        error = (previous["result"] or {}).get("error")
        if (error not in RETRYABLE_SEARCH_ERRORS or not isinstance(seed.get("search"), str)
                or type(page) is not int or not 1 <= page <= MAX_SEARCH_PAGE):
            raise ValueError("Search cannot be retried")
        return self._enqueue(message, principal, None, search=public_query(seed["search"]), search_page=page,
                             discovery_origin=discovery_origin)

    def submit_comments(self, message, principal, parent, *, page, sort):
        if type(page) is not int or not 1 <= page <= 3 or sort not in {"hot", "time"}:
            raise ValueError("Unsupported comment page")
        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        if not result or result.get("source", {}).get("kind") != "video":
            raise ValueError("No verified video task available")
        aid = result.get("metadata", {}).get("aid")
        if not aid:
            raise ValueError("Video does not have a confirmed aid")
        return self._enqueue(message, principal, result["source"]["url"],
                             comments={"aid": aid, "page": page, "sort": sort})

    def submit_thread(self, message, principal, parent, *, page, root):
        if type(page) is not int or not 1 <= page <= 3:
            raise ValueError("Unsupported thread page")
        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        kind = result.get("source", {}).get("kind") if result else None
        if kind not in {"video", "dynamic"}:
            raise ValueError("No verified comment sample available")
        sample = result.get("comments", result)
        aid = result.get("metadata", {}).get("aid")
        options = {}
        if kind == "dynamic":
            coords = sample.get("comment_target") or {}
            aid = coords.get("oid")
            if coords.get("type") not in {11, 17}:
                raise ValueError("No verified dynamic comment type")
            options["comment_type"] = coords["type"]
        if (not aid or sample.get("status") != "sampled"
                or not any(item["id"] == root for item in sample.get("items", ()))):
            raise ValueError("Root comment is outside the sampled page")
        return self._enqueue(message, principal, result["source"]["url"],
                             thread={"aid": aid, "root": root, "page": page, **options})

    def verified_reply_target(self, message, principal, parent):
        from fat_fish.external_platform.bili_comment_post import CommentIntent

        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        source = result.get("source", {}) if result else {}
        metadata = result.get("metadata", {}) if result else {}
        coords = ({"oid": metadata.get("aid"), "type": 1} if source.get("kind") == "video"
                  else metadata.get("comment_target") or {})
        return CommentIntent(source.get("url"), coords.get("oid"), coords.get("type"), "read-only")

    def verified_public_dynamic_target(self, message, principal, parent):
        from fat_fish.external_platform.video_interaction_publication import DynamicLikeIntent

        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        if (not result or result.get("status") not in {"partial", "complete"}
                or result.get("authentication") != "anonymous" or not result.get("metadata", {}).get("type")):
            raise ValueError("Dynamic interaction requires anonymous source evidence")
        source = result.get("source", {})
        return DynamicLikeIntent(source.get("url"), source.get("native_id"))

    def submit_reply_candidates(self, message, principal, parent, *, autonomous=False):
        intent = self.verified_reply_target(message, principal, parent)
        options = {"oid": intent.oid, "comment_type": intent.comment_type}
        if autonomous:
            service = self.autonomous_comments
            revision = service.revision() if service is not None else None
            if revision is None or not callable(getattr(self._public_writer(message), "suggest_reply", None)):
                raise ValueError("Autonomous replies need an enabled interaction grant and a chat model")
            return self._enqueue(message, principal, intent.target, reply_candidates=options,
                                 reply_auto_revision=revision, priority=3)
        return self._enqueue(message, principal, intent.target, reply_candidates=options)

    def submit_favorite_state(self, message, principal, parent):
        from fat_fish.external_platform.bili_comment_post import CommentIntent

        intent = self.verified_reply_target(message, principal, parent)
        folder = os.getenv("FFA_BILI_FAVORITE_FOLDER_ID")
        if intent.comment_type != 1 or not CommentIntent._id(folder):
            raise ValueError("Favorite state requires an admitted private folder and video")
        return self._enqueue(message, principal, intent.target, favorite_state={"aid": intent.oid, "folder": folder})

    def submit_subtitles(self, message, principal, parent, *, part, language, start_seconds=None, end_seconds=None):
        if type(part) is not int or not 1 <= part <= 100 or not re.fullmatch(r"[A-Za-z0-9-]{1,24}", language):
            raise ValueError("Unsupported subtitle track")
        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        if not result or result.get("source", {}).get("kind") != "video":
            raise ValueError("No verified video task available")
        parts = result.get("metadata", {}).get("parts", ())
        selected = next((item for item in parts if item["number"] == part), None)
        if not selected or not selected.get("cid"):
            raise ValueError("Video part is outside verified metadata")
        options = {"part": part, "cid": selected["cid"], "language": language}
        if start_seconds is not None or end_seconds is not None:
            duration = selected.get("duration_seconds")
            if (language == "list" or type(start_seconds) is not int or type(end_seconds) is not int
                    or type(duration) is not int or not 0 <= start_seconds < end_seconds <= min(duration, 1_000_000)
                    or end_seconds - start_seconds > 300):
                raise ValueError("Subtitle window is outside the verified part or exceeds 300 seconds")
            options.update(start_seconds=start_seconds, end_seconds=end_seconds)
        return self._enqueue(message, principal, result["source"]["url"], subtitles=options)


    def submit_related_videos(self, message, principal, target, *, discovery_origin=None):
        if not self.authorized(message, principal):
            raise PermissionError("Related video discovery is disabled")
        reference = bilibili_read.resolve(target)
        if not reference or reference.kind != "video" or not reference.native_id.startswith("BV"):
            raise ValueError("Related videos require a Bilibili BV link")
        return self._enqueue(message, principal, reference.url, related=True, discovery_origin=discovery_origin)

    def submit_creator_activity(self, message, principal, reference, *, discovery_origin=None):
        from fat_fish.external_platform.bili_creator_activity import creator_reference_uid

        if not self.authorized(message, principal):
            raise PermissionError("Creator reading is disabled")
        if uid := creator_reference_uid(reference):
            return self._enqueue(message, principal, "https://space.bilibili.com/" + uid, creator=uid,
                                 discovery_origin=discovery_origin)
        source_ref = bilibili_read.resolve(reference)
        if source_ref and source_ref.kind in {"video", "dynamic"}:
            return self._enqueue(message, principal, source_ref.url, creator_from_source=True,
                                 discovery_origin=discovery_origin)
        status = self.status(message, principal, reference)
        result = status["result"] if status and status["state"] == "succeeded" else None
        source = result.get("source", {}) if result else {}
        creator = result.get("metadata", {}).get("author_id") if result else None
        if (source.get("kind") not in {"video", "dynamic"} or not isinstance(creator, str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", creator)):
            raise ValueError("Creator activity requires verified creator metadata")
        source_name = result.get("metadata", {}).get("author")
        return self._enqueue(message, principal, source["url"], creator=creator, creator_name=source_name,
                             discovery_origin=discovery_origin)

    def submit_next_creator_activity(self, message, principal, *, discovery_origin=None):
        from fat_fish.external_platform.bili_creator_activity import (
            MAX_CREATOR_PAGES, creator_space_uid, valid_creator_offset,
        )

        previous = self.latest_discovery(message, principal)
        if not previous or previous["state"] != "succeeded":
            raise ValueError("No completed creator activity")
        seed = previous["seed"]
        result = previous["result"] or {}
        if not (seed.get("creator") or seed.get("creator_from_source")):
            raise ValueError("Latest discovery is not a creator activity")
        profile = result.get("creator") or {}
        continuation = result.get("creator_continuation") or {}
        uid = creator_space_uid(profile.get("url", ""))
        offsets = continuation.get("offsets")
        page = result.get("pagination", {}).get("page")
        previous_urls = continuation.get("previous_urls")
        if (not uid or profile.get("id") != uid or seed.get("creator", uid) != uid
                or type(page) is not int or not 1 <= page < MAX_CREATOR_PAGES
                or not isinstance(offsets, list) or len(offsets) != page
                or any(not valid_creator_offset(offset) for offset in offsets) or len(set(offsets)) != page
                or not isinstance(previous_urls, list) or len(previous_urls) > page * 6):
            raise ValueError("No verified creator activity continuation")
        return self._enqueue(message, principal, seed["target"], creator=uid, creator_name=profile.get("name"),
                             creator_continuation={"offsets": offsets, "previous_urls": previous_urls},
                             discovery_origin=discovery_origin)

    def _verified_media_part(self, message, principal, parent):
        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        return self._media_source_part(result or {})

    @staticmethod
    def _media_source_part(result):
        source = result.get("source", {})
        metadata = result.get("metadata", {})
        pages = metadata.get("parts")
        duration = metadata.get("duration_seconds")
        target = source.get("url")
        reference = bilibili_read.resolve(target) if isinstance(target, str) else None
        if (source.get("kind") != "video" or reference is None or reference.kind != "video" or reference.url != target
                or not isinstance(pages, list) or len(pages) != 1 or type(duration) is not int
                or not 1 <= duration <= 90 or not isinstance(pages[0], dict)
                or pages[0].get("number") != 1 or not isinstance(pages[0].get("cid"), str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", pages[0]["cid"])):
            raise ValueError("Media needs a verified short, single-part video")
        return target, {"cid": pages[0]["cid"], "duration": duration}

    def submit_chat_media(self, message, principal, evidence, *, mode, origin, authorize, dm_revision=None,
                          timestamp=None):
        from fat_fish.external_platform.bili_media import media_tools_configured, screenshot_time_valid

        if not self.authorized(message, principal):
            raise PermissionError("Owner external reading is disabled")
        if not isinstance(origin, str):
            raise LookupError("No verified delivery route")
        if not media_tools_configured():
            raise ValueError("Admitted sandbox media tools required")
        if evidence.get("authentication") != "anonymous" or evidence.get("status") != "partial":
            raise ValueError("Missing public video metadata")
        target, part = self._media_source_part(evidence)
        options = {"chat_media": True}
        if dm_revision is not None:
            options["dm_revision"] = dm_revision
        if mode == "transcribe":
            from fat_fish.external_platform.bili_audio_transcription import audio_transcription_configured

            if not audio_transcription_configured():
                raise ValueError("External speech transcription disabled")
            options["audio_transcription"] = part
        elif mode in {"frames", "subtitle-strip", "storyboard"}:
            from fat_fish.external_platform.bili_video_vision import vision_config

            config = vision_config()
            if not config or not callable(self.vision_provider):
                raise ValueError("External vision is not configured")
            options["vision_analysis"] = {**part, "config": config, "view": mode}
        elif mode in {"local-frames", "local-media"}:
            options["frames"] = {**part, "include_audio": mode == "local-media"}
        elif mode == "local-audio":
            options["audio_sample"] = part
        elif mode == "screenshot":
            if message.conversation.provider.platform not in {"qq", "lark"}:
                raise LookupError("This private route cannot deliver screenshots")
            if not screenshot_time_valid(timestamp, part["duration"]):
                raise ValueError("Screenshot timestamp outside verified video")
            options["screenshot"] = {**part, "seconds": timestamp}
        else:
            raise ValueError("Unknown chat media mode")
        if not authorize():
            raise PermissionError("Chat media authorization changed")
        return self._enqueue(message, principal, target, priority=1, discovery_origin=origin, **options)

    def submit_frames(self, message, principal, parent, *, include_audio=False):
        from fat_fish.external_platform.bili_media import media_tools_configured

        if not media_tools_configured():
            raise ValueError("Admitted sandbox media tools required")
        target, frames = self._verified_media_part(message, principal, parent)
        if include_audio:
            frames["include_audio"] = True
        return self._enqueue(message, principal, target, frames=frames)

    def submit_audio_transcription(self, message, principal, parent):
        from fat_fish.external_platform.bili_audio_transcription import audio_transcription_configured

        if not audio_transcription_configured():
            raise ValueError("External speech transcription disabled")
        target, audio = self._verified_media_part(message, principal, parent)
        return self._enqueue(message, principal, target, audio_transcription=audio)

    def submit_video_vision(self, message, principal, parent, *, view="frames"):
        from fat_fish.external_platform.bili_video_vision import vision_config

        config = vision_config()
        if not config or not callable(self.vision_provider):
            raise ValueError("External vision is not configured")
        target, part = self._verified_media_part(message, principal, parent)
        if view not in {"frames", "subtitle-strip", "storyboard"}:
            raise ValueError("Invalid video vision view")
        return self._enqueue(message, principal, target, vision_analysis={
            **part, "config": config, **({"view": view} if view != "frames" else {}),
        })

    def submit_exploration(self, message, principal, target=None, *, discovery_origin=None,
                           deliver_on_complete=False):
        if not self.authorized(message, principal):
            raise PermissionError("Owner external reading is disabled")
        bot = os.getenv("FFA_BILI_BOT_UID")
        kind = "owner" if deliver_on_complete else "assistant"
        revision, topics = self._exploration_interests(kind, bot, principal)
        if not bot or not topics or not self.exploration_configured:
            raise ValueError("Exploration needs explicitly enabled topics and DSH")
        start = int(message.event_id[:8], 16)
        exploration = {"bot": bot, "revision": revision, "kind": kind, "topic": topics[start % len(topics)]}
        if deliver_on_complete:
            exploration["deliver_on_complete"] = True
        if target is not None:
            ref = bilibili_read.resolve(target)
            if ref is None or ref.kind not in {"dynamic", "video"}:
                raise ValueError("Unsupported public exploration seed")
            if self.lookup_public_card is None and self.store.exploration_source_seen(bot, principal, ref.url, explicit=True):
                raise ExplorationAlreadyRead
            exploration["seed"] = ref.url
            exploration["videos_per_run"] = 1
        else:
            plan = self.store.plan(bot, kind=kind)
            exploration["videos_per_run"] = (
                plan["config"].get("videos_per_run", DEFAULT_EXPLORATION_VIDEOS) if plan is not None
                else DEFAULT_EXPLORATION_VIDEOS
            )
            if kind == "owner":
                exploration["topics"] = self._owner_round_topics(topics, start, exploration["videos_per_run"])
        return self._enqueue(message, principal, None, priority=3, exploration=exploration,
                             discovery_origin=discovery_origin)


    @staticmethod
    def _owner_round_topics(topics, start, limit):
        unique = tuple(dict.fromkeys(topics))
        offset = start % len(unique)
        return (unique[offset:] + unique[:offset])[:limit]

    def _exploration_interests(self, kind, bot, principal):
        if kind == "owner":
            revision, topics = ChatSettings.external_interest_snapshot(
                self.settings(), "user", principal, purpose="recommendation")
        else:
            revision, topics = ChatSettings.external_interest_snapshot(
                self.settings(), "bot", bot, purpose="exploration")
        from fat_fish.memory.experience import sensitive_information

        # Only discovery keywords admitted as public queries leave the host.
        public_topics = []
        for topic in topics:
            if kind == "owner" and sensitive_information(topic):
                continue
            try:
                public_topics.append(public_query(topic))
            except ValueError:
                continue
        return revision, tuple(public_topics)

    def configure_schedule(self, message, principal, args, *, kind="assistant"):
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot:
            raise ValueError("Bot UID required")
        authorize = lambda: self.authorized(message, principal, require_web=False)
        if not authorize():
            raise PermissionError("Owner exploration schedule is unavailable")
        if not args:
            return self.store.plan(bot, kind=kind)
        if args == ("off",):
            self.store.save_plan(bot, None, authorize=authorize, kind=kind)
            return self.store.plan(bot, kind=kind)
        if len(args) not in {5, 6, 7} or args[0] != "on":
            raise ValueError("Invalid exploration schedule")
        config = self._exploration_schedule_config(message, principal, args[1:], bot=bot, kind=kind)
        self.store.save_plan(bot, config, authorize=authorize, kind=kind)
        return self.store.plan(bot, kind=kind)

    def configure_daily_recommendation(self, message, principal, args):
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot or self.recommendations is None:
            raise ValueError("Daily recommendation is unavailable")
        authorize = lambda: self.authorized(message, principal, require_web=False)
        if not authorize():
            raise PermissionError("Daily recommendation authorization changed")
        if not args:
            plan = self.store.plan(bot, kind="owner")
            return bool(plan and plan["enabled"] and plan["config"].get("unified")
                        and self._owner_recommendation_matches(bot, principal, plan))
        if args == ("off",):
            self.store.save_daily_recommendation(bot, principal, None, None, authorize=authorize)
            return False
        if len(args) != 9 or args[0] != "on":
            raise ValueError("Invalid daily recommendation settings")
        config = self._exploration_schedule_config(message, principal, args[1:7], bot=bot, kind="owner",
                                                   max_expiry_days=31)
        channel, limit = args[7:]
        recommendation = self.recommendations.delivery_plan(
            message, principal, zone=ZoneInfo(config["timezone"]), expires=config["expires"],
            cadence={key: config[key] for key in ("starts", "stops")}, channel=channel, limit=limit,
        )
        config.update(unified=True, channel=channel, send_quota=recommendation["quota"])
        runtime = self.runtime()
        self.store.save_daily_recommendation(
            bot, principal, config, recommendation,
            authorize=lambda: authorize() and self.recommendations.authorized(runtime, message, principal),
        )
        return True

    def _exploration_schedule_config(self, message, principal, fields, *, bot, kind, max_expiry_days=None):
        if not self.exploration_configured:
            raise ValueError("DSH exploration runtime is not configured")
        tz_name, starts, stops, expiration, *limit = fields
        zone = ZoneInfo(tz_name)
        if any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) for value in (starts, stops)):
            raise ValueError("Invalid schedule window")
        validate_window(starts, stops)
        default_rounds = DEFAULT_EXPLORATION_ROUNDS if kind == 'owner' else DEFAULT_ASSISTANT_EXPLORATION_ROUNDS
        quota = int(limit[0]) if limit else default_rounds
        videos_per_run = int(limit[1]) if len(limit) == 2 else DEFAULT_EXPLORATION_VIDEOS
        if not (1 <= quota <= 12 and 1 <= videos_per_run <= MAX_EXPLORATION_VIDEOS):
            raise ValueError("Invalid exploration rounds or videos per round")
        window_minutes = (1440 if stops == "24:00" else int(stops[:2])*60+int(stops[3:])) - (
            int(starts[:2])*60+int(starts[3:]))
        if window_minutes < quota * 5:
            raise ValueError("Allow at least five minutes per exploration")
        expires = parse_expiry(expiration, self.store.clock(), max_days=max_expiry_days)
        revision, topics = self._exploration_interests(kind, bot, principal)
        if not topics:
            raise ValueError("No public exploration topics")
        return {"room": message.conversation.storage_key, "sender": message.sender.subject,
                  "principal": principal, "topics_revision": revision, "timezone": zone.key,
                  "starts": starts, "stops": stops, "expires": expires, "quota": quota,
                  "videos_per_run": videos_per_run}

    def enqueue_due(self):
        self.enqueue_due_exploration()
        self.enqueue_account_replies()
        if self.daily_summary is not None:
            self.daily_summary.enqueue()
        if self.recommendations is not None:
            self.recommendations.enqueue()

    def enqueue_account_replies(self):
        now = self.store.clock()
        if now < self.next_account_reply_check:
            return
        self.next_account_reply_check = now + 25
        service = self.autonomous_comments
        if service is None or (self.public_text is None and not callable(getattr(self.summarizer, "suggest_reply", None))):
            return
        revision = service.policy_revision()
        origin = service.settings.source(revision) if revision is not None else None
        if not origin:
            return
        seed = {**origin, "message": "account-comment-notifications", "platform_account": self._platform_account(),
                "target": None, "account_reply": revision}
        message = self._source_message(seed)
        if self.authorized(message, origin["principal"], require_web=False):
            self.store.submit(self.namespace(message, origin["principal"]),
                              key("bili-account-reply", self._platform_account(), int(now // 300)),
                              seed, priority=3, expires=now + 480)

    _account_reply_slice = bili_reply_tasks.account_reply_slice

    _read_mention_intent = staticmethod(bili_reply_tasks.read_mention_intent)

    _mention_may_read = bili_reply_tasks.mention_may_read

    _direct_video_context = bili_reply_tasks.direct_video_context

    _classify_reply_mention = bili_reply_tasks.classify_reply_mention

    def enqueue_due_exploration(self):
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot or not self.exploration_configured:
            return False
        assistant = self._enqueue_exploration_plan(bot, "assistant")
        owner = self._enqueue_exploration_plan(bot, "owner")
        return assistant or owner

    def _enqueue_exploration_plan(self, bot, kind):
        plan = self.store.plan(bot, kind=kind)
        if plan is None or not plan["enabled"]:
            return False
        config = plan["config"]
        if config.get("unified") and not self._owner_recommendation_matches(bot, config["principal"], plan):
            return False
        now = self.store.clock()
        local = datetime.fromtimestamp(now, ZoneInfo(config["timezone"]))
        schedule_key = bot if kind == "assistant" else f"owner:{bot}"
        slot = due_slot(schedule_key, local, config["starts"], config["stops"], config["quota"], now)
        if slot is None or now >= config["expires"]:
            return False
        index, window_end = slot
        revision, topics = self._exploration_interests(kind, bot, config["principal"])
        if revision != config["topics_revision"] or not topics:
            return False
        date = local.date()
        topic = topics[(date.toordinal() + index) % len(topics)]
        seed = {"room": config["room"], "sender": config["sender"], "principal": config["principal"],
                "message": f"exploration-{schedule_key}-{date}-{index}", "target": None,
                "platform_account": self._platform_account(),
                "exploration": {"bot": bot, "revision": revision, "kind": kind, "topic": topic,
                                "schedule": plan["revision"], "videos_per_run": config["videos_per_run"],
                                "deliver_on_complete": kind == "owner"}}
        if kind == "owner":
            seed["exploration"]["topics"] = self._owner_round_topics(
                topics, date.toordinal() + index * config["videos_per_run"], config["videos_per_run"],
            )
        message = self._source_message(seed)
        if not self.authorized(message, config["principal"]):
            return False
        return self.store.admit_exploration_day(bot, plan["revision"], date.isoformat(),
                                                self.namespace(message, config["principal"]), seed,
                                                min(now + 1800, window_end, config["expires"]),
                                                slot=index, kind=kind)

    @staticmethod
    def _source_message(seed):
        platform, instance, bot, kind, peer, thread = json.loads(seed["room"])
        address = ProviderId(platform, instance)
        room = Conversation(address, bot, ChatKind(kind), peer, thread)
        return MessageEvent(room, Account(address, seed["sender"]), seed["message"], 0, "")

    def _exploration_live(self, plan, principal):
        kind = plan.get("kind", "assistant")
        if kind not in {"owner", "assistant"}:
            return False
        revision, topics = self._exploration_interests(kind, plan["bot"], principal)
        if "schedule" in plan:
            current = self.store.plan(plan["bot"], kind=kind)
            if (not current or not current["enabled"] or current["revision"] != plan["schedule"]
                    or current["config"].get("principal") != principal):
                return False
            if current["config"].get("unified") and not self._owner_recommendation_matches(plan["bot"], principal, current):
                return False
        return bool(topics and plan["bot"] == os.getenv("FFA_BILI_BOT_UID") and revision == plan["revision"])

    def _owner_recommendation_matches(self, bot, principal, plan):
        sending = self.store.recommendation_plans(principal).get(principal)
        if not sending:
            return False
        config = sending["config"]
        return (config.get("trigger") == "exploration" and config.get("owner_schedule_revision") == plan["revision"]
                and config.get("bot") == bot and config.get("expires", 0) > self.store.clock()
                and plan["config"].get("principal") == principal)

    _explore_subtitle_parts = bili_exploration.explore_subtitle_parts

    _explore_public_context = bili_exploration.explore_public_context

    _explore_slice = bili_exploration.explore_slice

    _private_exploration_allowed = bili_exploration.private_exploration_allowed

    _compact_exploration = staticmethod(bili_exploration.compact_exploration)

    _summary_material = staticmethod(bili_exploration.summary_material)

    _summarize_segments = staticmethod(bili_exploration.summarize_segments)

    _filter_exploration_candidates = bili_exploration.filter_exploration_candidates

    _owner_candidate_slice = bili_exploration.owner_candidate_slice

    _read_private_recommendation_subtitles = staticmethod(bili_exploration.read_private_recommendation_subtitles)

    def recoverable_discovery_replies(self):
        for task, namespace, seed in self.store.pending_discovery_replies():
            message = self._source_message(seed)
            principal = seed["principal"]
            if message.conversation.kind is ChatKind.PRIVATE and namespace == self.namespace(message, principal):
                yield task, message, principal

    def _enqueue(self, message, principal, target, *, priority=2, discovery_origin=None, **options):
        if discovery_origin is not None and message.text.lstrip().startswith("/"):
            # Recovery reconstructs the event without its original message text.
            options["slash_notice"] = True
        return self.store.submit(
            self.namespace(message, principal), message.event_id,
            {"room": message.conversation.storage_key, "sender": message.sender.subject,
             "message": message.message_id, "principal": principal, "target": target,
             "platform_account": self._platform_account(), **options},
            priority=priority, expires=self.store.clock() + 1800, discovery_origin=discovery_origin,
        )

    _autonomous_reply_slice = bili_reply_tasks.autonomous_reply_slice

    _engagement_revisions = bili_engagement.engagement_revisions

    _engagement_slice = bili_engagement.engagement_slice

    async def _slice(self, lease):
        seed = lease.payload
        if "recommendation" in seed:
            if self.recommendations is None:
                return ReadSlice({"status": "paused", "reason": "recommendation_unavailable"})
            return await self.recommendations.run(lease)
        if "daily_summary" in seed:
            if self.daily_summary is None:
                return ReadSlice({"status": "paused", "reason": "daily_publication_unavailable"})
            return await self.daily_summary.run(lease)
        message = self._source_message(seed)
        room = message.conversation
        address = room.provider
        plan = seed.get("exploration")

        def read_granted():
            if seed.get("chat_media"):
                slot = self.runtime().connections.get(address)
                recalled = getattr(slot.provider, "is_recalled", None) if slot else None
                if slot is None or not slot.enabled or (recalled is not None and recalled(message)):
                    return False
            if "card_comment" in seed:
                return self._account_current(seed) and self._requested_card_authorized(message, seed["principal"])
            revision = seed.get("dm_revision")
            return (self._account_current(seed) and self.authorized(message, seed["principal"], require_web="account_reply" not in seed)
                    and (revision is None or self.dm_revision is not None
                         and self.dm_revision(message, seed["principal"]) == revision)
                    and (not plan or self._exploration_live(plan, seed["principal"])))

        async def can_read():
            return await asyncio.to_thread(read_granted)

        if not await can_read():
            raise PermissionError("Owner external read grant changed")
        session_scope = SessionScope(key(address.platform, address.instance, self._platform_account()), seed["principal"],
                                     room.storage_key, lease.task_id)
        if "account_reply" in seed:
            return await self._account_reply_slice(lease, message, session_scope, read_granted)
        if "reply_auto_revision" in seed:
            return await self._autonomous_reply_slice(lease, message, session_scope, read_granted)
        checkpoint = lease.checkpoint or {}
        if self.public_text is not None and "comment_proposal" in checkpoint and not checkpoint.get("chat_core_draft"):
            evidence = checkpoint.get("suggest_comment") or checkpoint.get("evidence") or {}
            return ReadSlice({**evidence, "interaction": {"state": "proposal_superseded"}})
        public_writer = self._public_writer(message)
        if "card_comment" in seed or "card_comment" in checkpoint:
            from fat_fish.memory.reading_recall import active_refs, background, references

            refs = checkpoint.get("reading_refs")
            target = seed["target"] if "card_comment" in seed else checkpoint["suggest_comment"]["source"]["url"]
            card = seed.get("card_comment") or checkpoint["card_comment"]
            revision = seed.get("comment_revision") or checkpoint.get("revision")
            service = self.autonomous_comments

            async def comment_enabled():
                return (revision is not None and service is not None
                        and await asyncio.to_thread(service.revision) == revision)

            async def card_allows():
                return (await can_read() and await comment_enabled() and self.card_indexed is not None
                        and await asyncio.to_thread(active_refs, self.reading_recall, target, refs)
                        and await self.card_indexed(message, seed["principal"], target, card, exploration=bool(plan)))

            learning = checkpoint.get("suggest_comment") is None and seed.get("learn_interest")
            if self.card_indexed is None or (not learning and not await comment_enabled()):
                return ReadSlice({"status": "revoked"})
            if not await self.card_indexed(message, seed["principal"], target, card, exploration=bool(plan)):
                return ReadSlice(checkpoint, resume_after=5)
            if "comment_proposal" in checkpoint:
                evidence = checkpoint["suggest_comment"]
                result = await service.submit(message, seed["principal"], lease.task_id, evidence,
                    checkpoint["comment_proposal"], revision,
                    lambda: read_granted() and self.store.authorizes_effect(lease), verify_evidence=card_allows)
                if plan and result.get("state") == "succeeded" and callable(getattr(public_writer, "suggest_engagement", None)):
                    revisions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
                    revisions.pop("comment", None)
                    if revisions:
                        return ReadSlice({"engagement_evidence": {**evidence, "comment": result},
                                          "engagement_revisions": revisions, "engagement_card": card}, resume_after=0)
                return ReadSlice({**evidence, "interaction": result})
            if "suggest_comment" in checkpoint:
                evidence = checkpoint["suggest_comment"]
                run = getattr(public_writer, "suggest_comment", None)
                if not callable(run):
                    return ReadSlice({"status": "unavailable"})
                if self.reading_recall and evidence.get("authentication") == "anonymous":
                    hits = await self.reading_recall.related_readings(
                        target, (evidence.get("metadata") or {}).get("title"),
                        (evidence.get("summary") or {}).get("text") or evidence.get("text"), limit=3)
                    if hits:
                        refs = references(hits)
                        checkpoint = {**checkpoint, "reading_refs": refs}
                        evidence = {**evidence, "reading_background": background(hits)}
                proposal = await run(session_scope, evidence, card_allows)
                if not proposal or not await card_allows():
                    return ReadSlice({"status": "skipped"})
                return ReadSlice(self._draft_checkpoint(checkpoint, comment_proposal=proposal), resume_after=0)
            evidence = json.loads(await bilibili_read.read_target(target, public_only=True, read_subtitles=True))
            metadata = evidence.get("metadata", {})
            if evidence.get("status") != "complete" or evidence.get("authentication") != "anonymous":
                return ReadSlice({"status": "insufficient_public_evidence"})
            if learning:
                await self._learn_from_reading(evidence, read_granted)
            if not await comment_enabled() or not await asyncio.to_thread(service.target_allowed, metadata.get("author_id")):
                return ReadSlice({"status": "done"})
            return ReadSlice({"card_comment": card, "suggest_comment": {**evidence, "origin": "requested_card"},
                              "revision": revision}, resume_after=0)
        if plan and lease.checkpoint and "engagement_evidence" in lease.checkpoint:
            engagement_scope = SessionScope(session_scope.instance, session_scope.principal,
                                            session_scope.conversation, lease.task_id + ":engagement")
            return await self._engagement_slice(lease, message, engagement_scope, read_granted)
        if lease.checkpoint and "comment_proposal" in lease.checkpoint:
            checkpoint = lease.checkpoint
            interaction = (await self.autonomous_comments.submit(
                message, seed["principal"], lease.task_id, checkpoint["evidence"],
                checkpoint["comment_proposal"], checkpoint["revision"], read_granted,
            ) if self.autonomous_comments is not None else {"state": "disabled"})
            return ReadSlice({**checkpoint["evidence"], "interaction": interaction})
        if lease.checkpoint and "suggest_comment" in lease.checkpoint:
            checkpoint = lease.checkpoint
            evidence = checkpoint["suggest_comment"]
            run = getattr(public_writer, "suggest_comment", None)

            async def may_comment():
                return (self.autonomous_comments is not None and await can_read() and
                        await asyncio.to_thread(self.autonomous_comments.revision) == checkpoint["revision"])

            if not callable(run) or not await may_comment():
                return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
            scope = SessionScope(session_scope.instance, session_scope.principal, session_scope.conversation,
                                 lease.task_id + ":comment")
            proposal = await run(scope, evidence, may_comment)
            if not proposal or not await may_comment():
                return ReadSlice({**evidence, "interaction": {"state": "skipped"}})
            draft = self._draft_checkpoint({"evidence": evidence, "revision": checkpoint["revision"]},
                                           comment_proposal=proposal)
            return ReadSlice(draft, resume_after=0)
        if lease.checkpoint and "experience_evidence" in lease.checkpoint:
            return await bili_exploration.finish_experience(self, lease, message, read_granted, can_read, public_writer)
        if "summary_evidence" in checkpoint or "recommendation_evidence" in checkpoint:
            return await bili_exploration.summarize_or_recommend(self, lease, message, session_scope, checkpoint, can_read, public_writer)
        if plan:
            return await self._explore_slice(lease, session_scope, can_read)
        if search := seed.get("search"):
            result = await search_videos(search, page=seed.get("search_page", 1))
        elif seed.get("related"):
            result = await related_videos(seed["target"])
        elif subtitles := seed.get("subtitles"):
            result = await bilibili_read.read_target_subtitles(seed["target"], **subtitles)
        elif thread := seed.get("thread"):
            result = await bilibili_read.read_target_thread(seed["target"], **thread)
        elif comments := seed.get("comments"):
            result = await bilibili_read.read_target_comments(seed["target"], **comments)
        elif favorite := seed.get("favorite_state"):
            from fat_fish.external_platform.bili_favorite_state import read_favorite_state

            result = await read_favorite_state(seed["target"], **favorite)
        elif candidates := seed.get("reply_candidates"):
            from fat_fish.external_platform.bili_reply_candidates import read_reply_candidates

            result = await read_reply_candidates(seed["target"], **candidates)
        elif seed.get("creator") or seed.get("creator_from_source"):
            from fat_fish.external_platform.bili_creator_activity import read_creator_activity

            if seed.get("creator_from_source"):
                anchor = (lease.checkpoint or {}).get("creator_anchor")
                if anchor is None:
                    content = json.loads(await bilibili_read.read_target(seed["target"], public_only=True))
                    if not await can_read():
                        raise PermissionError("Creator reading grant changed")
                    metadata = content.get("metadata", {})
                    creator = metadata.get("author_id")
                    if not isinstance(creator, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", creator):
                        return ReadSlice({"status": "unavailable", "reason": "无法核实这个内容的创作者。"}, failed=True)
                    return ReadSlice({"creator_anchor": {"id": creator, "name": metadata.get("author")}}, resume_after=0)
            else:
                anchor = {"id": seed["creator"], "name": seed.get("creator_name")}
            continuation = seed.get("creator_continuation") or {}
            result = await read_creator_activity(anchor["id"], source_name=anchor["name"], **continuation)
            if seed.get("creator_from_source") or bilibili_read.resolve(seed["target"]):
                result["anchor"] = seed["target"]
        elif audio := seed.get("audio_transcription"):
            from fat_fish.external_platform.bili_audio_transcription import transcribe_public_video

            def authorize_upload():
                return read_granted() and self.store.authorizes_effect(lease)

            result = await transcribe_public_video(
                seed["target"], **audio, workspace=self.store.path.parent.resolve() / "ffa-public-audio",
                authorize=authorize_upload,
                claim=lambda: authorize_upload() and self.store.claim_media_dispatch(lease, "audio_transcription"),
            )
        elif vision := seed.get("vision_analysis"):
            from fat_fish.external_platform.bili_video_vision import analyze_public_video

            def authorize_vision():
                return read_granted() and self.store.authorizes_effect(lease)

            result = await analyze_public_video(
                seed["target"], **vision, workspace=self.store.path.parent.resolve() / "ffa-public-vision",
                lookup=self.vision_provider, authorize=authorize_vision,
                claim=lambda: authorize_vision() and self.store.claim_media_dispatch(lease, "vision_analysis"),
            )
        elif screenshot := seed.get("screenshot"):
            from fat_fish.external_platform.bili_media import read_video_screenshot

            result, image = await read_video_screenshot(
                seed["target"], **screenshot, workspace=self.store.path.parent.resolve() / "ffa-public-screenshots",
            )
            if not await can_read():
                raise PermissionError("Screenshot access changed")
            return ReadSlice({**result, "purpose": "screenshot"}, failed=image is None, screenshot=image)
        elif frames := seed.get("frames"):
            from fat_fish.external_platform.bili_media import read_video_frames

            result = await read_video_frames(seed["target"], **frames)
        elif audio_sample := seed.get("audio_sample"):
            from fat_fish.external_platform.bili_media import read_video_audio

            result = await read_video_audio(
                seed["target"], **audio_sample, public_workspace=self.store.path.parent.resolve() / "ffa-public-audio",
            )
        else:
            reference = bilibili_read.resolve(seed["target"])
            options = {"owner_dynamic": True} if reference and reference.kind == "dynamic" else {}
            result = json.loads(await bilibili_read.read_target(seed["target"], include_comments=True, **options))
        if not await can_read():
            raise PermissionError("Owner external read grant changed")
        if (self.summarizer is not None and not any(key in seed for key in (
                "comments", "thread", "subtitles", "search", "related", "frames", "creator", "creator_from_source", "reply_candidates",
                "favorite_state", "audio_sample", "audio_transcription", "vision_analysis"))
                and result.get("status") in {"partial", "complete"}
                and permits_summary_evidence(result)):
            return ReadSlice({"summary_evidence": result}, resume_after=0)
        if seed.get("chat_media"):
            result = {**result, "purpose": "chat_media"}
        return ReadSlice(result, failed=result.get("status") == "unavailable")

    def status(self, message, principal, task_id=None):
        if not self.authorized(message, principal):
            raise PermissionError("Owner external reading is disabled")
        def scope_current(seed):
            favorite = seed.get("favorite_state")
            return (self._account_current(seed) and
                    (favorite is None or favorite["folder"] == os.getenv("FFA_BILI_FAVORITE_FOLDER_ID")))

        return self.store.status(self.namespace(message, principal), task_id, account_current=scope_current)


    def cancel(self, message, principal, task_id):
        if not self.authorized(message, principal, require_web=False):
            raise PermissionError("Owner external read cancellation is unavailable")
        return self.store.cancel(self.namespace(message, principal), task_id)
